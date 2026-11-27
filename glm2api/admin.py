"""Admin dashboard: do everything from the website — set up a secure password,
add accounts (separate email + password), log them in via the browser (auto-solve
or noVNC), and watch the token pool.  All state persists to /data."""

from __future__ import annotations

import asyncio
import pathlib
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from . import auth, db
from .accounts import account_manager
from .config import settings
from .relays import (curl_available, egress_pool, relay_auth_headers, relay_get,
                     relay_request_url, tor_session)
from .worker import worker_hub, minter_hub

router = APIRouter()


def _authed(request: Request) -> bool:
    return auth.valid_session(request.cookies.get(auth.COOKIE_NAME))


def _json(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(content=data, status_code=status)


# --------------------------------------------------------------------------- #
# Pages
# --------------------------------------------------------------------------- #
@router.get("/", response_class=HTMLResponse)
@router.get("/admin", response_class=HTMLResponse)
async def admin_home(request: Request):
    # Always 200 (HF healthchecks GET / and won't follow a redirect).
    if not auth.is_configured():
        return HTMLResponse(_PAGE_SETUP)
    if not _authed(request):
        return HTMLResponse(_PAGE_LOGIN)
    return HTMLResponse(_dashboard_html())


@router.get("/worker", response_class=HTMLResponse)
async def worker_page(request: Request):
    """The browser-worker tab: keep it open to route upstream calls via your IP."""
    if not auth.is_configured():
        return HTMLResponse(_PAGE_SETUP)
    if not _authed(request):
        return HTMLResponse(_PAGE_LOGIN)
    return HTMLResponse(_worker_html())


@router.get("/worker/glm-client.js")
async def worker_client_js(request: Request):
    if not _authed(request):
        return Response(status_code=401)
    js = _glm_client_js()
    if js is None:
        return Response("// glm-client.js not found", status_code=404,
                        media_type="application/javascript")
    return Response(js, media_type="application/javascript; charset=utf-8",
                    headers={"Cache-Control": "no-store"})


@router.get("/minter", response_class=HTMLResponse)
async def minter_page(request: Request):
    """PUBLIC captcha-minter tab (no auth). Mint-only: the hub behind this page
    has no completion dispatch, so nothing sensitive can ever reach it."""
    return HTMLResponse(_minter_html())


@router.get("/minter/glm-client.js")
async def minter_client_js():
    js = _glm_client_js()
    if js is None:
        return Response("// glm-client.js not found", status_code=404,
                        media_type="application/javascript")
    return Response(js, media_type="application/javascript; charset=utf-8",
                    headers={"Cache-Control": "no-store"})


# --------------------------------------------------------------------------- #
# Auth APIs
# --------------------------------------------------------------------------- #
@router.post("/admin/api/setup")
async def api_setup(request: Request):
    if auth.is_configured():
        return _json({"ok": False, "error": "already configured"}, 400)
    body = await request.json()
    pw = (body.get("password") or "").strip()
    if len(pw) < 8:
        return _json({"ok": False, "error": "password must be at least 8 characters"}, 400)
    auth.set_admin_password(pw)
    resp = _json({"ok": True})
    resp.set_cookie(auth.COOKIE_NAME, auth.issue_session(), httponly=True,
                    samesite="lax", max_age=auth.SESSION_TTL)
    return resp


@router.post("/admin/api/login")
async def api_login(request: Request):
    body = await request.json()
    if not auth.check_admin_password((body.get("password") or "")):
        return _json({"ok": False, "error": "wrong password"}, 401)
    resp = _json({"ok": True})
    resp.set_cookie(auth.COOKIE_NAME, auth.issue_session(), httponly=True,
                    samesite="lax", max_age=auth.SESSION_TTL)
    return resp


@router.get("/admin/api/authcheck")
async def api_authcheck(request: Request):
    """Used by nginx auth_request to gate /novnc/ behind the admin session."""
    return _json({"ok": True}) if _authed(request) else _json({"ok": False}, 401)


@router.post("/admin/api/password")
async def api_change_password(request: Request):
    """Change the admin password from the Overview tab. Requires the current
    password; the acting browser gets a fresh session cookie (the signing
    secret doesn't rotate, so other open sessions stay valid until they
    expire — note this in the UI)."""
    if (g := _guard(request)):
        return g
    body = await request.json()
    if not auth.check_admin_password((body.get("current") or "")):
        return _json({"ok": False, "error": "current password is wrong"}, 401)
    pw = (body.get("password") or "").strip()
    if len(pw) < 8:
        return _json({"ok": False, "error": "new password must be at least 8 characters"}, 400)
    auth.set_admin_password(pw)
    resp = _json({"ok": True})
    resp.set_cookie(auth.COOKIE_NAME, auth.issue_session(), httponly=True,
                    samesite="lax", max_age=auth.SESSION_TTL)
    return resp


@router.post("/admin/api/logout")
async def api_logout():
    resp = _json({"ok": True})
    resp.delete_cookie(auth.COOKIE_NAME)
    return resp


# --------------------------------------------------------------------------- #
# Account APIs (all require auth)
# --------------------------------------------------------------------------- #
def _guard(request: Request):
    return None if _authed(request) else _json({"ok": False, "error": "unauthorized"}, 401)


def _safe_account(a: dict) -> dict:
    return {
        "id": a["id"], "email": a["email"], "status": a["status"],
        "note": a.get("note") or "", "last_used": a.get("last_used"),
        "last_login": a.get("last_login"), "fail_count": a.get("fail_count") or 0,
        "has_token": bool(a.get("token")),
        "paused": bool(a.get("paused")),
        "consecutive_errors": a.get("consecutive_errors") or 0,
        "total_requests": a.get("total_requests") or 0,
        "last_error": (a.get("last_error") or "")[:120],
    }


def _egress_with_stats() -> dict[str, Any]:
    """Egress pool summary with each candidate's lifetime request/error counts
    (from the async usage counters) merged on, so the Egress tab can show
    which relay / circuit / tab served how many requests."""
    from .stats import stats as _usage
    egress = egress_pool.summary()
    try:
        by_egress = getattr(_usage, "by_egress", {}) or {}
        for c in egress.get("candidates", []):
            m = by_egress.get(c.get("key", "")) or {}
            if m:
                c["reqs"] = m.get("served", 0)
                c["errs"] = m.get("errors", 0)
                if m.get("last_error"):
                    c["last_error"] = m["last_error"]
    except Exception:
        pass
    return egress


@router.get("/admin/api/status")
async def api_status(request: Request):
    if (g := _guard(request)):
        return g
    return _json({
        "ok": True,
        "pool": account_manager.pool_summary(),
        "login_state": account_manager.login_state,
        "accounts": [_safe_account(a) for a in db.list_accounts()],
        "novnc_url": settings.novnc_url,
        "login_captcha_mode": settings.login_captcha_mode,
        "auth_required": bool(settings.api_keys),
        "api_base": "/v1",
        "worker": worker_hub.summary(),
        "minter": minter_hub.summary(),
        "egress": _egress_with_stats(),
    })


@router.get("/admin/api/stats")
async def api_stats(request: Request):
    """Usage statistics — async-counted, zero request-path latency."""
    if (g := _guard(request)):
        return g
    from .stats import stats
    return _json({"ok": True, "stats": stats.snapshot()})


# --------------------------------------------------------------------------- #
# Debug log (runtime-toggleable flow tracer)
# --------------------------------------------------------------------------- #
@router.get("/admin/api/debuglog")
async def api_debuglog(request: Request):
    """Read the flow tracer ring buffer. ?last=N  ?kind=request|upstream|parser|parser_reject|out"""
    if (g := _guard(request)):
        return g
    from . import debug
    last = int(request.query_params.get("last", "500"))
    kind = request.query_params.get("kind") or None
    return _json({"ok": True, "debug": debug.snapshot(last=last, kind=kind)})


@router.post("/admin/api/debuglog")
async def api_debuglog_toggle(request: Request):
    """Toggle the tracer at runtime: {"on": true|false}."""
    if (g := _guard(request)):
        return g
    from . import debug
    b = await request.json()
    debug.set_on(bool(b.get("on", True)))
    return _json({"ok": True, "enabled": debug.is_on()})


@router.delete("/admin/api/debuglog")
async def api_debuglog_clear(request: Request):
    """Clear the ring buffer."""
    if (g := _guard(request)):
        return g
    from . import debug
    debug.clear()
    return _json({"ok": True})



# ---- account pause/resume + error tracking ----
@router.post("/admin/api/accounts/{account_id}/pause")
async def api_account_pause(request: Request, account_id: int):
    if (g := _guard(request)): return g
    from .db import pause_account
    pause_account(account_id)
    return _json({"ok": True})


@router.post("/admin/api/accounts/{account_id}/resume")
async def api_account_resume(request: Request, account_id: int):
    if (g := _guard(request)): return g
    from .db import resume_account
    resume_account(account_id)
    return _json({"ok": True})


@router.post("/admin/api/accounts/{account_id}/revive")
async def api_account_revive(request: Request, account_id: int):
    """Undead: status -> active, errors cleared. For accounts wrongly sent
    to dead (e.g. by a misconfigured relay's 401 being misread as z.ai auth
    failure). Only revives accounts that still HAVE a token — a dead account
    with no token needs a re-login instead."""
    if (g := _guard(request)): return g
    from .db import get_account, update_account, resume_account
    acct = get_account(account_id)
    if not acct:
        return _json({"ok": False, "error": "account not found"}, 404)
    if not acct.get("token"):
        return _json({"ok": False, "error": "no token — use Login instead"}, 400)
    update_account(account_id, status="active")
    resume_account(account_id)  # paused=0 + consecutive_errors=0
    return _json({"ok": True})


@router.post("/admin/api/accounts/revive-all")
async def api_accounts_revive_all(request: Request):
    """Revive every dead/paused account that still holds a token — one click
    to recover from a relay misconfiguration wiping the pool."""
    if (g := _guard(request)): return g
    from .db import list_accounts, update_account, resume_account
    revived = 0
    for a in list_accounts():
        if a.get("token") and (a.get("status") != "active" or a.get("paused")):
            update_account(a["id"], status="active")
            resume_account(a["id"])
            revived += 1
    return _json({"ok": True, "revived": revived})


@router.post("/admin/api/minters/kill")
async def api_minters_kill(request: Request):
    """Force-disconnect EVERY public minter tab. Their pages auto-reconnect
    with fresh state, so this doubles as a revive: it clears wedged mint
    loops / F011 storms on over-used tabs without the visitor doing anything."""
    if (g := _guard(request)):
        return g
    killed = await minter_hub.kill_all()
    return _json({"ok": True, "killed": killed})


@router.get("/admin/api/retry-settings")
async def api_retry_settings_get(request: Request):
    if (g := _guard(request)): return g
    from .db import get_setting
    return _json({"ok": True, **{
        "retry_patterns": get_setting("retry_patterns", ""),
        "retry_delay_ms": int(get_setting("retry_delay_ms", "500") or "500"),
        "auto_pause_threshold": int(get_setting("auto_pause_threshold", "5") or "5"),
    }})


@router.post("/admin/api/retry-settings")
async def api_retry_settings_set(request: Request):
    if (g := _guard(request)): return g
    from .db import set_setting
    b = await request.json()
    set_setting("retry_patterns", b.get("retry_patterns", ""))
    set_setting("retry_delay_ms", str(b.get("retry_delay_ms", 500)))
    set_setting("auto_pause_threshold", str(b.get("auto_pause_threshold", 5)))
    return _json({"ok": True})


@router.post("/admin/api/factory/refresh")
async def api_factory_refresh(request: Request):
    """Force a harvest NOW: clear any retry hold + kill the current device
    session so the next keeper tick (~2s) re-harvests, through tor if enabled.
    Runs against the LIVE app provider (request.app.state.captcha), not a
    freshly built chain."""
    if (g := _guard(request)): return g
    caps = request.app.state.captcha
    from .feilin_provider import FeilinFactoryProvider
    # unwrap the pooled dispatcher to the real factory (chain: Dispatch
    # -> Feilin -> Queued -> ...; any depth)
    target = caps
    for _ in range(6):
        if isinstance(target, FeilinFactoryProvider):
            break
        nxt = getattr(target, "_inner", None)
        if nxt is None:
            break
        target = nxt
    if isinstance(target, FeilinFactoryProvider):
        try:
            from . import db
            db.set_setting("factory_harvest_hold", "")  # clear any hold
        except Exception:
            pass
        with target._lock:
            target._dev = None  # next keeper tick harvests fresh
        return _json({"ok": True, "status": target.status()})
    return _json({"ok": False, "error": "factory provider not active "
                f"(provider chain: {type(caps).__name__})"}, 400)


@router.get("/admin/api/factory/control")
async def api_factory_control_get(request: Request):
    if (g := _guard(request)): return g
    from .feilin_provider import _ctl_get, _ctl_burst, _harvest_hold_left, _harvest_tor_flag
    ctl = _ctl_get()
    ctl["burst"] = _ctl_burst()
    ctl["harvest_hold_left"] = _harvest_hold_left() or None
    ctl["harvest_tor"] = _harvest_tor_flag()
    # live factory status (queue, session age, counters) from the real chain
    caps = request.app.state.captcha
    st = getattr(caps, "status", None)
    if callable(st):
        try:
            ctl["factory"] = st()
        except Exception:
            pass
    return _json({"ok": True, **ctl})


@router.post("/admin/api/factory/control")
async def api_factory_control_set(request: Request):
    """Set factory controls: {mode, harvest_delay, burst, harvest_tor}."""
    if (g := _guard(request)): return g
    from .feilin_provider import _ctl_set, _harvest_tor_flag
    b = await request.json()
    mode = b.get("mode")
    if mode is not None and mode not in ("on", "no_harvest", "off"):
        return _json({"ok": False, "error": "mode must be on | no_harvest | off"}, 400)
    try:
        delay = float(b.get("harvest_delay")) if b.get("harvest_delay") is not None else None
    except (TypeError, ValueError):
        return _json({"ok": False, "error": "harvest_delay must be a number"}, 400)
    burst = b.get("burst")
    if burst is not None:
        try:
            burst = int(burst)
        except (TypeError, ValueError):
            return _json({"ok": False, "error": "burst must be an integer"}, 400)
    out = _ctl_set(mode=mode, harvest_delay=delay, burst=burst)
    if b.get("harvest_tor") is not None:
        try:
            from . import db
            db.set_setting("factory_harvest_tor", "1" if b.get("harvest_tor") else "0")
        except Exception:
            pass
    out["harvest_tor"] = _harvest_tor_flag()
    return _json({"ok": True, **out})


@router.get("/admin/api/captcha/sources")
async def api_captcha_sources_get(request: Request):
    """Captcha control panel: every mint source with its priority, halt state
    and slow-factor, plus live counters. Priority order = try order."""
    if (g := _guard(request)): return g
    from .server import _captcha_source_state
    return _json({"ok": True, "sources": _captcha_source_state()})


@router.post("/admin/api/captcha/sources")
async def api_captcha_sources_set(request: Request):
    """Update source controls: {order: [names], halted: {name: bool},
    slow: {name: seconds}}. Unknown names are ignored."""
    if (g := _guard(request)): return g
    from .server import _captcha_source_state, _captcha_source_update
    b = await request.json()
    try:
        _captcha_source_update(b)
    except Exception as e:
        return _json({"ok": False, "error": str(e)}, 400)
    return _json({"ok": True, "sources": _captcha_source_state()})


@router.post("/admin/api/relays/pause")
async def api_relay_pause(request: Request):
    if (g := _guard(request)): return g
    from .relays import egress_pool
    b = await request.json()
    egress_pool.pause_relay(b.get("url", ""))
    return _json({"ok": True})


@router.post("/admin/api/relays/resume")
async def api_relay_resume(request: Request):
    if (g := _guard(request)): return g
    from .relays import egress_pool
    b = await request.json()
    egress_pool.resume_relay(b.get("url", ""))
    return _json({"ok": True})


@router.get("/admin/api/egress-status")
async def api_egress_status(request: Request):
    if (g := _guard(request)): return g
    from .relays import egress_pool
    cs = egress_pool.candidates()
    from .stats import stats as _usage
    be = getattr(_usage, "by_egress", {}) or {}
    out = []
    for e in cs:
        m = be.get(e.key) or {}
        out.append({"key": e.key, "kind": e.kind,
                    "cooldown_left": round(egress_pool.cooldown_left(e.key), 0),
                    "reqs": m.get("served", 0), "errs": m.get("errors", 0),
                    "last_error": m.get("last_error", "")})
    return _json({"ok": True, "egress": out})

@router.get("/admin/api/fallback")
async def api_fallback_get(request: Request):
    """Read the always-tool fallback toggle."""
    if (g := _guard(request)):
        return g
    from .db import get_setting
    on = (get_setting("always_tool_fallback", "0") or "0") == "1"
    return _json({"ok": True, "enabled": on})


@router.post("/admin/api/fallback")
async def api_fallback_set(request: Request):
    """Set the always-tool fallback toggle: {"on": true|false}."""
    if (g := _guard(request)):
        return g
    from .db import get_setting, set_setting
    b = await request.json()
    set_setting("always_tool_fallback", "1" if b.get("on") else "0")
    return _json({"ok": True, "enabled": bool(b.get("on"))})


# --------------------------------------------------------------------------- #
# Prompt injections (Prompts tab)
# --------------------------------------------------------------------------- #
@router.get("/admin/api/prompts")
async def api_prompts_list(request: Request):
    if (g := _guard(request)):
        return g
    rows = db.list_injections()
    for r in rows:
        r["content_head"] = (r.get("content") or "")[:80]
    return _json({"ok": True, "prompts": rows})


@router.post("/admin/api/prompts")
async def api_prompts_add(request: Request):
    if (g := _guard(request)):
        return g
    b = await request.json()
    content = (b.get("content") or "").strip()
    if not content:
        return _json({"ok": False, "error": "content is required"}, 400)
    row = db.add_injection(
        name=b.get("name") or "",
        content=content,
        role=b.get("role") or "user",
        position=b.get("position") or "after_system",
        model_filter=b.get("model_filter") or "",
    )
    return _json({"ok": True, "prompt": row})


@router.post("/admin/api/prompts/{injection_id}")
async def api_prompts_update(request: Request, injection_id: int):
    if (g := _guard(request)):
        return g
    b = await request.json()
    fields = {k: b[k] for k in
              ("name", "content", "role", "position", "model_filter", "enabled")
              if k in b}
    if not fields:
        return _json({"ok": False, "error": "no fields to update"}, 400)
    db.update_injection(injection_id, **fields)
    return _json({"ok": True})


@router.delete("/admin/api/prompts/{injection_id}")
async def api_prompts_delete(request: Request, injection_id: int):
    if (g := _guard(request)):
        return g
    db.delete_injection(injection_id)
    return _json({"ok": True})


@router.post("/admin/api/accounts")
async def api_add_account(request: Request):
    if (g := _guard(request)):
        return g
    body = await request.json()
    email = (body.get("email") or "").strip()
    password = body.get("password") or ""
    if not email or not password:
        return _json({"ok": False, "error": "email and password are required"}, 400)
    acct = db.add_account(email, password, (body.get("note") or "").strip())
    return _json({"ok": True, "account": _safe_account(acct)})


@router.post("/admin/api/accounts/token")
async def api_add_token(request: Request):
    """Add an account from a pasted JWT / signin-response JSON — no browser, no captcha."""
    if (g := _guard(request)):
        return g
    from .accounts import add_account_from_blob
    b = await request.json()
    blob = b.get("blob") or b.get("token") or ""
    res = add_account_from_blob(blob, (b.get("note") or "").strip())
    return _json(res, 200 if res.get("ok") else 400)


@router.delete("/admin/api/accounts/{account_id}")
async def api_delete_account(request: Request, account_id: int):
    if (g := _guard(request)):
        return g
    db.delete_account(account_id)
    return _json({"ok": True})


@router.post("/admin/api/accounts/{account_id}/login")
async def api_account_login(request: Request, account_id: int):
    if (g := _guard(request)):
        return g
    if account_manager.login_state.get("active"):
        return _json({"ok": False, "error": "a login is already in progress"}, 409)
    # fire-and-forget; progress is polled via /admin/api/status
    asyncio.create_task(account_manager.login_account(account_id))
    return _json({"ok": True, "message": "login started"})


@router.post("/admin/api/login/stop")
async def api_login_stop(request: Request):
    if (g := _guard(request)):
        return g
    return _json(await account_manager.stop_login())


@router.post("/admin/api/login/manual")
async def api_login_manual(request: Request):
    if (g := _guard(request)):
        return g
    b = await request.json()
    return _json(account_manager.set_manual(bool(b.get("on", True))))


@router.post("/admin/api/login/refresh")
async def api_login_refresh(request: Request):
    if (g := _guard(request)):
        return g
    return _json(await account_manager.refresh_puzzle())


# ---- outbound proxy (Webshare etc.) ----
@router.get("/admin/api/proxy")
async def api_proxy_get(request: Request):
    if (g := _guard(request)):
        return g
    from .proxies import proxy_manager
    return _json({"ok": True, **proxy_manager.summary()})


@router.post("/admin/api/proxy")
async def api_proxy_set(request: Request):
    if (g := _guard(request)):
        return g
    from .proxies import proxy_manager
    b = await request.json()
    proxy_manager.save(b.get("text", ""), enabled=bool(b.get("enabled", False)))
    # restart the warm captcha browser so the new proxy applies immediately
    prov = getattr(request.app.state, "captcha", None)
    reset = getattr(prov, "reset", None)
    if reset:
        try:
            await reset()
        except Exception:
            pass
    return _json({"ok": True, **proxy_manager.summary()})


@router.post("/admin/api/proxy/test")
async def api_proxy_test(request: Request):
    if (g := _guard(request)):
        return g
    from .proxies import proxy_manager, parse_proxy, test_proxy
    b = await request.json()
    text = b.get("text")
    # test the proxies in the textarea if provided, else the saved ones
    proxies = ([p for ln in (text or "").splitlines() if (p := parse_proxy(ln))]
               if text is not None else proxy_manager.proxies())
    if not proxies:
        return _json({"ok": False, "error": "no valid proxies to test"}, 400)
    results = await asyncio.gather(*[test_proxy(p) for p in proxies[:10]])
    return _json({"ok": True, "results": results})


# ---- relay egress pool (CF / Vercel / Railway reverse-proxy workers) ----
@router.get("/admin/api/relays")
async def api_relays_get(request: Request):
    if (g := _guard(request)):
        return g
    return _json({"ok": True, **_egress_with_stats()})


@router.post("/admin/api/relays")
async def api_relays_set(request: Request):
    if (g := _guard(request)):
        return g
    b = await request.json()
    egress_pool.save(b.get("text", ""), enabled=bool(b.get("enabled", False)))
    return _json({"ok": True, **_egress_with_stats()})


@router.post("/admin/api/relays/test")
async def api_relays_test(request: Request):
    """Fetch api.ipify.org THROUGH each relay — shows the egress IP chat.z.ai
    would see, and proves the relay allows the host at all."""
    if (g := _guard(request)):
        return g
    import time as _time

    import httpx
    b = await request.json()
    text = b.get("text")
    relays = ([ln.strip() for ln in (text or "").splitlines()
               if ln.strip() and not ln.strip().startswith("#")]
              if text is not None else egress_pool.relays())
    if not relays:
        return _json({"ok": False, "error": "no relays to test"}, 400)

    async def one(relay: str) -> dict:
        url = relay_request_url(relay, "https://api.ipify.org?format=json")
        t0 = _time.monotonic()
        try:
            if curl_available():
                # Chrome-shaped TLS — Cloudflare drops Python hellos to
                # *.workers.dev from datacenter IPs (see relays.py).
                r = await relay_get(url, relay_auth_headers(relay), timeout=20.0)
            else:
                # IPv4-pinned like ZaiClient._get_client — see the note there.
                async with httpx.AsyncClient(
                    timeout=20.0,
                    transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0"),
                ) as c:
                    r = await c.get(url, headers=relay_auth_headers(relay))
            ms = int((_time.monotonic() - t0) * 1000)
            if r.status_code == 403:
                return {"ok": False, "relay": relay,
                        "error": f"host not allowed on this relay (403) — add api.ipify.org to its allowlist"}
            if r.status_code == 401:
                return {"ok": False, "relay": relay, "error": "bad PROXY_KEY (401)"}
            ip = (r.json().get("ip") if r.headers.get("content-type", "").startswith("application/json")
                  else r.text.strip())
            return {"ok": True, "relay": relay, "ip": ip, "ms": ms}
        except Exception as e:  # noqa: BLE001
            # bare ConnectErrors stringify to "" — surface the type too
            return {"ok": False, "relay": relay, "error": str(e) or type(e).__name__}

    results = await asyncio.gather(*[one(r) for r in relays])
    return _json({"ok": True, "results": results})



@router.get("/admin/api/mintrelays")
async def api_mintrelays_get(request: Request):
    """Dashboard mint-relay config (Egress tab)."""
    if (g := _guard(request)):
        return g
    from .db import get_setting
    return _json({"ok": True,
                  "enabled": (get_setting("mint_relays_enabled", "0") or "0") == "1",
                  "relays": get_setting("mint_relays", "") or ""})


@router.post("/admin/api/mintrelays")
async def api_mintrelays_set(request: Request):
    if (g := _guard(request)):
        return g
    from .db import get_setting, set_setting
    b = await request.json()
    set_setting("mint_relays", (b.get("relays") or "").strip())
    if "enabled" in b:
        set_setting("mint_relays_enabled", "1" if b.get("enabled") else "0")
    return _json({"ok": True})


@router.post("/admin/api/mintrelays/test")
async def api_mintrelays_test(request: Request):
    """Dual-protocol mint test against the posted/current relay list."""
    if (g := _guard(request)):
        return g
    import time as _t
    from .captcha import RemoteProvider
    b = await request.json()
    raw = (b.get("relays") if isinstance(b.get("relays"), str) else None)
    urls = ([u.strip() for u in raw.replace(",", chr(10)).splitlines() if u.strip()]
            if raw is not None else [])
    p = RemoteProvider(urls or [b.get("url")] if b.get("url") else urls)
    if not p._env_urls:
        return _json({"ok": False, "error": "no relay urls to test"}, 400)
    t0 = _t.monotonic()
    param = await p.mint()
    return _json({"ok": bool(param),
                  "param_head": (param or "")[:60],
                  "ms": int((_t.monotonic() - t0) * 1000)})


@router.post("/admin/api/relays/cooldowns/clear")
async def api_relays_clear_cooldowns(request: Request):
    if (g := _guard(request)):
        return g
    egress_pool.clear_cooldowns()
    return _json({"ok": True, **_egress_with_stats()})


# ---- tor egress pool (local Tor daemon, SOCKS-isolated circuits) ----
@router.get("/admin/api/tor")
async def api_tor_get(request: Request):
    if (g := _guard(request)):
        return g
    host, port = egress_pool.tor_socks()
    return _json({"ok": True, "enabled": egress_pool.tor_enabled(),
                  "host": host, "port": port, "circuits": egress_pool.tor_circuit_count()})


@router.post("/admin/api/tor")
async def api_tor_set(request: Request):
    if (g := _guard(request)):
        return g
    b = await request.json()
    egress_pool.save_tor(enabled=bool(b.get("enabled", False)),
                         host=str(b.get("host") or "127.0.0.1"),
                         port=b.get("port"), circuits=b.get("circuits"))
    host, port = egress_pool.tor_socks()
    return _json({"ok": True, "enabled": egress_pool.tor_enabled(),
                  "host": host, "port": port, "circuits": egress_pool.tor_circuit_count()})


@router.post("/admin/api/tor/test")
async def api_tor_test(request: Request):
    """Fetch api.ipify.org THROUGH each Tor circuit — one distinct
    username:password pair on Tor's SOCKS port = one isolated circuit = its
    own exit IP, so the test proves rotation the same way the relay test
    proves relay egress IPs."""
    if (g := _guard(request)):
        return g
    import time as _time
    if not curl_available():
        return _json({"ok": False, "error": "curl_cffi unavailable"}, 400)

    async def one(key: str, proxy: str) -> dict:
        t0 = _time.monotonic()
        try:
            r = await tor_session(proxy).get("https://api.ipify.org?format=json",
                                             timeout=45.0)
            ms = int((_time.monotonic() - t0) * 1000)
            ip = (r.json().get("ip")
                  if r.headers.get("content-type", "").startswith("application/json")
                  else r.text.strip())
            return {"ok": True, "circuit": key, "ip": ip, "ms": ms}
        except Exception as e:  # noqa: BLE001 — dead circuit / tor down
            return {"ok": False, "circuit": key,
                    "error": (str(e) or type(e).__name__)[:120]}

    results = await asyncio.gather(*[one(k, p) for k, p in egress_pool.tor_proxies()])
    return _json({"ok": True, "results": results})


# ---- tor-relay pool (external tor-relay deployments — the standalone repo) ----
@router.get("/admin/api/torrelays")
async def api_torrelays_get(request: Request):
    if (g := _guard(request)):
        return g
    return _json({"ok": True, "enabled": egress_pool.tor_relays_enabled(),
                  "raw": egress_pool.tor_relays_raw(),
                  "tor_lock": egress_pool.tor_lock(),
                  "count": len(egress_pool.tor_relays()),
                  "max_retries": egress_pool.tor_settings()["max_retries"],
                  "no_cooldown": egress_pool.tor_settings()["no_cooldown"]})


@router.post("/admin/api/torrelays")
async def api_torrelays_set(request: Request):
    if (g := _guard(request)):
        return g
    b = await request.json()
    egress_pool.save_tor_relays(b.get("text", ""), enabled=bool(b.get("enabled", False)))
    if "max_retries" in b or "no_cooldown" in b:
        egress_pool.save_tor_settings(
            max_retries=int(b.get("max_retries", 2)),
            no_cooldown=bool(b.get("no_cooldown", True)),
        )
    return _json({"ok": True, "enabled": egress_pool.tor_relays_enabled(),
                  "raw": egress_pool.tor_relays_raw(),
                  "tor_lock": egress_pool.tor_lock(),
                  "count": len(egress_pool.tor_relays()),
                  "max_retries": egress_pool.tor_settings()["max_retries"],
                  "no_cooldown": egress_pool.tor_settings()["no_cooldown"]})


@router.post("/admin/api/torrelays/lock")
async def api_torrelays_lock(request: Request):
    """Tor-lock: pin ALL egress traffic to tor relays only."""
    if (g := _guard(request)):
        return g
    b = await request.json()
    egress_pool.set_tor_lock(bool(b.get("on", False)))
    return _json({"ok": True, "tor_lock": egress_pool.tor_lock()})


@router.post("/admin/api/torrelays/test")
async def api_torrelays_test(request: Request):
    """Fetch api.ipify.org THROUGH each tor-relay — shows the Tor exit IP that
    relay was using at probe time (the next request gets a fresh one). Tests
    EVERY configured tor-relay, no cap."""
    if (g := _guard(request)):
        return g
    import time as _time
    b = await request.json()
    text = b.get("text")
    relays = ([ln.strip() for ln in (text or "").splitlines()
               if ln.strip() and not ln.strip().startswith("#")]
              if text is not None else egress_pool.tor_relays())
    if not relays:
        return _json({"ok": False, "error": "no tor relays to test"}, 400)

    async def one(relay: str) -> dict:
        """Probe a tor-relay 3x — each probe rides a FRESH circuit, so a healthy
        relay shows DIFFERENT exit IPs and the rotation is visible, not
        theoretical."""
        url = relay_request_url(relay, "https://api.ipify.org?format=json")
        t0 = _time.monotonic()
        ips: list = []
        last_err = None
        for _probe in range(3):
            try:
                if curl_available():
                    r = await relay_get(url, relay_auth_headers(relay), timeout=60.0)
                else:
                    import httpx
                    async with httpx.AsyncClient(timeout=60.0) as c:
                        r = await c.get(url, headers=relay_auth_headers(relay))
                if r.status_code == 403:
                    return {"ok": False, "relay": relay,
                            "error": "host not allowed (403) — add api.ipify.org to the relay ALLOW_HOSTS"}
                if r.status_code == 401:
                    return {"ok": False, "relay": relay, "error": "bad PROXY_KEY (401)"}
                ip = (r.json().get("ip") if r.headers.get("content-type", "").startswith("application/json")
                      else r.text.strip())
                if ip:
                    ips.append(ip)
            except Exception as e:  # noqa: BLE001
                last_err = e
        if not ips:
            return {"ok": False, "relay": relay,
                    "error": (str(last_err) or "all probes failed")[:120]}
        return {"ok": True, "relay": relay, "ips": ips,
                "distinct": len(set(ips)),
                "ms": int((_time.monotonic() - t0) * 1000)}

    results = await asyncio.gather(*[one(r) for r in relays])
    return _json({"ok": True, "results": results})


# ---- live manual slider bar (dashboard range -> real browser handle) ----
@router.get("/admin/api/slide/geometry")
async def api_slide_geometry(request: Request):
    if (g := _guard(request)):
        return g
    return _json(await account_manager.slide_geometry())


@router.post("/admin/api/slide/start")
async def api_slide_start(request: Request):
    if (g := _guard(request)):
        return g
    return _json(await account_manager.slide_start())


@router.post("/admin/api/slide/move")
async def api_slide_move(request: Request):
    if (g := _guard(request)):
        return g
    b = await request.json()
    return _json(await account_manager.slide_move(b.get("fraction", 0)))


@router.post("/admin/api/slide/end")
async def api_slide_end(request: Request):
    if (g := _guard(request)):
        return g
    return _json(await account_manager.slide_end())


# ---- manual screenshot panel (dpsk-style, no VNC) ----
# Concurrent pollers share ONE capture: a request that arrives while a capture
# is in flight awaits the SAME task (same frame); a capture finished within the
# last _SHOT_CACHE_S is reused via the done task's result. Never two parallel
# page.screenshot() encodes piling up on the CPU, and no client is queued.
_shot_task: asyncio.Task | None = None
_shot_ts: float = 0.0
_SHOT_CACHE_S = 0.25


@router.get("/admin/api/screenshot")
async def api_screenshot(request: Request):
    global _shot_task, _shot_ts
    if not _authed(request):
        return Response(status_code=401)
    import time as _time

    async def _capture() -> Optional[bytes]:
        return await account_manager.screenshot()

    now = _time.monotonic()
    if _shot_task is None or (_shot_task.done() and now - _shot_ts >= _SHOT_CACHE_S):
        _shot_task = asyncio.ensure_future(_capture())
        _shot_ts = now
    img = await _shot_task
    if not img:
        return Response(status_code=404)
    return Response(content=img, media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@router.post("/admin/api/drag")
async def api_drag(request: Request):
    if (g := _guard(request)):
        return g
    b = await request.json()
    try:
        await account_manager.drag(float(b["x1"]), float(b["y1"]), float(b["x2"]), float(b["y2"]))
        return _json({"ok": True})
    except Exception as e:  # noqa: BLE001
        return _json({"ok": False, "error": str(e)}, 400)


@router.post("/admin/api/click")
async def api_click(request: Request):
    if (g := _guard(request)):
        return g
    b = await request.json()
    try:
        await account_manager.click(float(b["x"]), float(b["y"]))
        return _json({"ok": True})
    except Exception as e:  # noqa: BLE001
        return _json({"ok": False, "error": str(e)}, 400)


@router.post("/admin/api/submit")
async def api_submit(request: Request):
    if (g := _guard(request)):
        return g
    await account_manager.submit()
    return _json({"ok": True})


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #
_CSS = """
:root{
  --bg:#0d1117; --bg2:#010409; --card:#161b22; --bd:#30363d; --bd2:#21262d;
  --fg:#e6edf3; --mut:#8b949e; --acc:#2ea043; --acc2:#3fd0a0;
  --ok:#3fb950; --bad:#f85149; --warn:#d29922; --info:#2f81f7;
}
*{box-sizing:border-box}
html,body{margin:0;overflow-x:hidden;max-width:100%}
body{
  font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  background:var(--bg); color:var(--fg); -webkit-text-size-adjust:100%;
  background-image:
    radial-gradient(900px 500px at 12% -10%, rgba(46,160,67,.12), transparent 60%),
    radial-gradient(800px 500px at 100% 0%, rgba(63,208,160,.09), transparent 55%);
  background-attachment:fixed; min-height:100vh;
}
a{color:var(--acc);text-decoration:none;cursor:pointer}a:hover{text-decoration:underline}
.wrap{max-width:1040px;margin:0 auto;padding:22px 16px calc(60px + env(safe-area-inset-bottom))}

/* top bar */
.bar{display:flex;align-items:center;gap:13px;margin-bottom:18px}
.logo{width:42px;height:42px;border-radius:12px;display:grid;place-items:center;font-size:22px;flex:none;
  background:linear-gradient(135deg,var(--acc),var(--acc2));box-shadow:0 6px 22px rgba(46,160,67,.35);font-weight:800;color:#06210f}
.bar h1{font-size:21px;margin:0;font-weight:700;letter-spacing:-.01em}
.bar h1 b{background:linear-gradient(90deg,var(--acc),var(--acc2));-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
.bar .sub{color:var(--mut);font-size:12.5px;margin-top:1px}
.bar .sp{flex:1}

/* tabs */
.tabs{position:sticky;top:0;z-index:20;display:flex;gap:6px;padding:7px;margin:0 0 20px;
  background:rgba(13,17,23,.82);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);
  border:1px solid var(--bd);border-radius:13px;
  overflow-x:auto;overflow-y:hidden;cursor:grab;scrollbar-width:thin;
  -webkit-overflow-scrolling:touch;user-select:none}
.tabs.dragging{cursor:grabbing;scrollbar-color:var(--acc) transparent}
.tabs::-webkit-scrollbar{height:5px}
.tabs::-webkit-scrollbar-thumb{background:var(--acc);border-radius:3px}
.tab{flex:1 0 auto;background:transparent;color:var(--mut);border:0;padding:11px 8px;border-radius:9px;
  cursor:pointer;font-weight:600;font-size:14px;transition:.15s;white-space:nowrap}
.tab:hover{color:var(--fg)}
.tab.on{background:linear-gradient(135deg,var(--acc),var(--acc2));color:#06210f;box-shadow:0 4px 14px rgba(46,160,67,.3)}
.panel[hidden]{display:none}

/* cards */
.card{background:linear-gradient(180deg,var(--card),rgba(22,27,34,.6));border:1px solid var(--bd);
  border-radius:14px;padding:18px;margin-bottom:16px}
.card h2{font-size:12px;margin:0 0 14px;color:var(--mut);text-transform:uppercase;letter-spacing:.08em;font-weight:700;
  display:flex;align-items:center}
.card h2 .n{color:var(--acc);background:rgba(46,160,67,.12);border:1px solid rgba(46,160,67,.25);
  border-radius:20px;padding:1px 9px;margin-left:8px;font-size:11px}

/* stats */
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.stat{background:var(--bg);border:1px solid var(--bd2);border-radius:12px;padding:14px 12px;text-align:center}
.stat b{display:block;font-size:25px;font-weight:700;line-height:1.1}
.stat span{color:var(--mut);font-size:11.5px}

/* inputs / buttons */
input,button,textarea{font:inherit}
input,textarea{background:var(--bg2);border:1px solid var(--bd);color:var(--fg);
  padding:11px 13px;border-radius:10px;width:100%;transition:.15s;font-size:15px}
input:focus,textarea:focus{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px rgba(46,160,67,.18)}
button{background:linear-gradient(135deg,var(--acc),var(--acc2));color:#06210f;border:0;
  padding:11px 17px;border-radius:10px;cursor:pointer;font-weight:700;white-space:nowrap;transition:.15s}
button:hover{filter:brightness(1.07)}button:active{transform:translateY(1px)}
button:disabled{opacity:.5;cursor:default;filter:none}
button.ghost{background:transparent;border:1px solid var(--bd);color:var(--fg);font-weight:600}
button.ghost:hover{border-color:var(--acc);background:rgba(46,160,67,.08)}
button.danger{background:transparent;border:1px solid var(--bad);color:var(--bad);font-weight:600}
button.danger:hover{background:rgba(248,81,73,.1)}
button.sm{padding:7px 13px;font-size:13px;border-radius:9px}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.err{color:var(--bad);font-size:13px;min-height:16px;margin-top:8px}
.hint{color:var(--mut);font-size:13px}
code,.tag{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
code{background:var(--bg2);border:1px solid var(--bd);padding:1px 6px;border-radius:5px;font-size:.92em;color:var(--acc2)}

/* copy lines */
.copyline{display:flex;align-items:center;justify-content:space-between;gap:10px;
  background:var(--bg2);border:1px solid var(--bd);border-radius:10px;padding:11px 13px;cursor:pointer;transition:.15s}
.copyline:hover{border-color:var(--acc)}
.copyline .v{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;color:var(--acc2);word-break:break-all}
.copyline .ic{color:var(--mut);font-size:13px;flex:none}
.kv{display:grid;grid-template-columns:auto 1fr;gap:10px 16px;align-items:center}
.kv .k{color:var(--mut);font-size:13px}

/* accounts */
.acct{display:flex;align-items:center;justify-content:space-between;gap:12px;
  background:var(--bg);border:1px solid var(--bd2);border-radius:12px;padding:13px 14px;margin-bottom:10px;flex-wrap:wrap}
.acct .em{font-weight:600;word-break:break-all}
.acct .meta{color:var(--mut);font-size:12px;margin-top:2px}
.badge{padding:2px 10px;border-radius:20px;font-size:11.5px;font-weight:600;display:inline-block}
.b-active{background:rgba(63,185,80,.15);color:var(--ok);border:1px solid rgba(63,185,80,.3)}
.b-new{background:rgba(210,153,34,.15);color:var(--warn);border:1px solid rgba(210,153,34,.3)}
.b-dead{background:rgba(248,81,73,.15);color:var(--bad);border:1px solid rgba(248,81,73,.3)}
.b-logging_in{background:rgba(47,129,247,.15);color:var(--info);border:1px solid rgba(47,129,247,.3)}
.b-tok{background:rgba(46,160,67,.14);color:var(--acc2);border:1px solid rgba(46,160,67,.3)}

/* login session panel */
.login-panel{border-color:rgba(47,129,247,.4);box-shadow:0 0 0 1px rgba(47,129,247,.15)}
#shot{width:100%;max-width:960px;border:1px solid var(--bd);border-radius:10px;cursor:crosshair;
  user-select:none;background:#000;display:block}
#slidebar{width:100%;max-width:960px;accent-color:var(--acc);cursor:grab;margin-top:4px}

/* proxies */
.pxr{display:flex;align-items:center;justify-content:space-between;gap:10px;
  background:var(--bg);border:1px solid var(--bd2);border-radius:10px;padding:9px 12px;margin-top:8px;flex-wrap:wrap}
.pxr .srv{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;word-break:break-all}
.pxr .res{font-size:12.5px;font-weight:600;white-space:nowrap}
.pxr .res.ok{color:var(--ok)}.pxr .res.bad{color:var(--bad)}
.warnbox{background:rgba(210,153,34,.1);border:1px solid rgba(210,153,34,.35);border-radius:10px;
  padding:11px 13px;margin-bottom:14px;font-size:13px;color:var(--warn)}

/* models */
.mtoolbar{display:flex;gap:10px;align-items:center;margin-bottom:14px;flex-wrap:wrap}
.fam{color:var(--mut);font-size:11.5px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;
  margin:18px 2px 10px;display:flex;align-items:center;gap:8px}
.fam::after{content:"";flex:1;height:1px;background:var(--bd2)}
.fam:first-child{margin-top:0}
.mgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px}
.mcard{text-align:left;background:var(--card);border:1px solid var(--bd);border-radius:11px;
  padding:12px 13px;cursor:pointer;transition:.13s;display:flex;flex-direction:column;gap:8px;min-width:0;width:100%}
.mcard:hover{border-color:var(--acc);background:rgba(46,160,67,.07);transform:translateY(-1px)}
.mcard .mid{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13.5px;font-weight:600;
  word-break:break-all;color:var(--fg)}
.mcard .abs{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.ab{font-size:10.5px;font-weight:600;padding:2px 7px;border-radius:6px;border:1px solid transparent}
.ab-free{color:#7ee0a5;background:rgba(63,185,80,.12);border-color:rgba(63,185,80,.25)}
.ab-acct{color:#9db4ff;background:rgba(47,129,247,.12);border-color:rgba(47,129,247,.28)}
.mcard .cp{font-size:11px;color:var(--mut)}
.mwrap{display:flex;flex-direction:column;gap:6px}
.mwrap .mcard{width:100%}
.vrow{display:flex;gap:5px;flex-wrap:wrap;padding:0 2px}
.vchip{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:10.5px;line-height:1;
  color:var(--mut);background:var(--card);border:1px solid var(--bd2);border-radius:999px;
  padding:4px 7px;cursor:pointer;user-select:none}
.vchip:hover{color:var(--acc);border-color:var(--acc)}

/* docs */
.doc h3{font-size:14.5px;margin:20px 0 8px;color:var(--fg)}
.doc h3:first-child{margin-top:0}
.doc p{margin:0 0 10px;color:#c9d1d9;font-size:14px}
.doc ul{margin:0 0 12px;padding-left:20px;color:#c9d1d9;font-size:14px}
.doc li{margin:4px 0}
.pre{background:var(--bg2);border:1px solid var(--bd);border-radius:10px;padding:12px 14px;margin:0 0 14px;
  font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px;color:#c9d1d9;
  overflow-x:auto;white-space:pre;cursor:pointer;transition:.15s}
.pre:hover{border-color:var(--acc)}
.pre .k{color:var(--acc2)}.pre .c{color:var(--mut)}

/* auth pages */
.center{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:20px}
.auth{background:linear-gradient(180deg,var(--card),rgba(22,27,34,.6));border:1px solid var(--bd);
  border-radius:18px;padding:30px;width:380px;max-width:100%;box-shadow:0 20px 60px rgba(0,0,0,.45)}
.auth .logo{margin:0 auto 16px}
.auth h1{margin:0 0 6px;text-align:center;font-size:22px}
.auth h1 b{background:linear-gradient(90deg,var(--acc),var(--acc2));-webkit-background-clip:text;background-clip:text;-webkit-text-fill-color:transparent}
.auth p{color:var(--mut);margin:0 0 18px;text-align:center;font-size:13.5px}
.auth input{margin-bottom:12px}.auth button{width:100%;margin-top:4px}

/* toast */
#toast{position:fixed;left:50%;bottom:calc(24px + env(safe-area-inset-bottom));transform:translate(-50%,160%);
  background:var(--acc);color:#06210f;padding:11px 18px;border-radius:11px;font-weight:700;font-size:13.5px;
  box-shadow:0 10px 30px rgba(0,0,0,.5);z-index:999;transition:transform .25s cubic-bezier(.2,.9,.3,1);max-width:90vw}
#toast.show{transform:translate(-50%,0)}

::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-thumb{background:#30363d;border-radius:6px}

@media(max-width:560px){
  .wrap{padding:16px 12px 50px}
  .stats{grid-template-columns:repeat(2,1fr)}
  .bar h1{font-size:19px}
  .row{flex-direction:column;align-items:stretch}
  .row>input,.row>button{width:100%}
  .mgrid{grid-template-columns:1fr}
  .acct{align-items:flex-start}
  .kv{grid-template-columns:1fr;gap:3px 0}
  .kv .k{margin-top:9px}
}
"""


_PAGE_SETUP = ("""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=color-scheme content=dark><title>glm2api · setup</title><style>__CSS__</style></head>
<body><div class=center><div class=auth>
<div class=logo>◈</div>
<h1>Welcome to <b>glm2api</b></h1>
<p>Create a secure admin password to protect this dashboard.</p>
<input id=pw type=password placeholder="New admin password (min 8 chars)" autofocus>
<input id=pw2 type=password placeholder="Confirm password">
<div class=err id=err></div>
<button onclick=setup()>Create password</button>
</div></div>
<script>
var pw=document.getElementById('pw'),pw2=document.getElementById('pw2'),err=document.getElementById('err');
function setup(){
 if(pw.value!==pw2.value){err.textContent="Passwords don't match";return}
 fetch('/admin/api/setup',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({password:pw.value})})
  .then(function(r){return r.json()}).then(function(d){if(d.ok)location.reload();else err.textContent=d.error||'Failed';})
  .catch(function(){err.textContent='Network error'});
}
pw.addEventListener('keydown',function(e){if(e.key==='Enter')pw2.focus()});
pw2.addEventListener('keydown',function(e){if(e.key==='Enter')setup()});
</script></body></html>""").replace("__CSS__", _CSS)

_PAGE_LOGIN = ("""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=color-scheme content=dark><title>glm2api · login</title><style>__CSS__</style></head>
<body><div class=center><div class=auth>
<div class=logo>◈</div>
<h1><b>glm2api</b></h1>
<p>Enter your admin password to continue.</p>
<input id=pw type=password placeholder="Admin password" autofocus>
<div class=err id=err></div>
<button onclick=login()>Sign in</button>
</div></div>
<script>
var pw=document.getElementById('pw'),err=document.getElementById('err');
function login(){
 fetch('/admin/api/login',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({password:pw.value})})
  .then(function(r){return r.json()}).then(function(d){if(d.ok)location.href='/admin';else err.textContent=d.error||'Failed';})
  .catch(function(){err.textContent='Network error'});
}
pw.addEventListener('keydown',function(e){if(e.key==='Enter')login()});
</script></body></html>""").replace("__CSS__", _CSS)


_DASH_HTML = r"""<!doctype html>
<html lang=en><head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1.0,viewport-fit=cover">
<meta name=color-scheme content=dark>
<title>glm2api · dashboard</title>
<style>__CSS__</style>
</head>
<body>
<div id=toast>copied</div>
<div class=wrap>

  <div class=bar>
    <div class=logo>◈</div>
    <div>
      <h1><b>glm2api</b> dashboard</h1>
      <div class=sub>OpenAI-compatible proxy for chat.z.ai (GLM)</div>
    </div>
    <div class=sp></div>
    <button class=ghost onclick=logout()>Log out</button>
  </div>

  <div class=tabs role=tablist>
    <button class="tab on" data-t=overview onclick="tab('overview')">Overview</button>
    <button class=tab data-t=accounts onclick="tab('accounts')">Accounts</button>
    <button class=tab data-t=models onclick="tab('models')">Models</button>
    <button class=tab data-t=proxies onclick="tab('proxies')">Proxies</button>
    <button class=tab data-t=relays onclick="tab('relays')">Egress</button>
    <button class=tab data-t=stats onclick="tab('stats')">Stats</button>
    <button class=tab data-t=debug onclick="tab('debug')">Debug</button>
    <button class=tab data-t=prompts onclick="tab('prompts')">Prompts</button>
    <button class=tab data-t=docs onclick="tab('docs')">Docs</button>
    <button class=tab data-t=settings onclick="tab('settings')">Settings</button>
  </div>

  <!-- ───────── OVERVIEW ───────── -->
  <section id=t-overview class=panel>

    <div class=card>
      <div class=stats>
        <div class=stat><b id=s-active>–</b><span>active accounts</span></div>
        <div class=stat><b id=s-total>–</b><span>total accounts</span></div>
        <div class=stat><b id=s-dead>–</b><span>dead</span></div>
        <div class=stat><b id=s-models>–</b><span>models</span></div>
      </div>
    </div>

    <div class=card>
      <h2>Connect your client</h2>
      <div class=kv>
        <div class=k>Base URL</div>
        <div class=copyline onclick="copy(location.origin+'/v1','Base URL')">
          <span class=v id=base-url>/v1</span><span class=ic>📋 copy</span>
        </div>
        <div class=k>API key</div>
        <div class=copyline id=keyline onclick=copyKey()>
          <span class=v id=key-note>checking…</span><span class=ic>📋</span>
        </div>
        <div class=k>Models list</div>
        <div class=copyline onclick="copy(location.origin+'/v1/models','Models endpoint')">
          <span class=v id=models-url>/v1/models</span><span class=ic>📋</span>
        </div>
      </div>
      <p class=hint style="margin-bottom:0">Drop-in for <b>JanitorAI</b>, <b>SillyTavern</b>, Lumiverse, or any OpenAI client. Paste the Base URL as the reverse-proxy / custom endpoint, then pick a model from the <a onclick="tab('models')">Models</a> tab.</p>
    </div>

    <div class=card>
      <h2>Browser worker <span class=n id=wk-n>off</span></h2>
      <p class=hint style="margin:0 0 12px">Open a <b>worker tab</b> to route <b>every</b> upstream chat.z.ai call through <b>your own browser's IP</b> — it beats the datacenter-IP block for <i>any</i> client using <code>/v1</code> (JanitorAI, SillyTavern, scripts), with no proxy and no per-app setup. Keep the tab open while you're using the API; close it and the proxy falls back to the server IP.</p>
      <div class=row>
        <button onclick="window.open('/worker','glm-worker','width=520,height=620')">Open worker tab</button>
        <button class=ghost onclick="window.open('/minter','glm-minter','width=520,height=620')">Open public minter</button>
        <button class=ghost onclick="window.open('/dev','glm-devweb','width=1100,height=780')">Open dev web</button>
        <span class=hint id=wk-status>checking…</span>
      </div>
      <p class=hint id=minter-status style="margin:8px 0 0">minters: checking…</p>
      <p class=hint style="margin:8px 0 0">Share <b><code>/minter</code></b> publicly: it's a <b>mint-only</b> page — visitors' browsers just solve Aliyun captchas locally (no traffic flows through them, nothing stored, no completion jobs possible). Their mints join the pool as tier 2, after your own worker tab.</p>
    </div>

    <div class=card>
      <h2>Accounts</h2>
      <p class=hint style="margin:0">Add chat.z.ai accounts and run the live <b>browser login</b> (slide-captcha auto-solver, with a manual screenshot fallback) on the <a onclick="tab('accounts')">Accounts&nbsp;→</a> tab. The pool rotates least-recently-used and auto-retries the next account on capacity / 5xx / 401 errors.</p>
    </div>

    <div class=card>
      <h2>Dashboard password</h2>
      <div class=row style="gap:8px;flex-wrap:wrap">
        <input id=pw-cur type=password placeholder="Current password" autocomplete=current-password style="flex:2;min-width:150px">
        <input id=pw-new type=password placeholder="New password (min 8 chars)" autocomplete=new-password style="flex:2;min-width:150px">
        <button id=pw-btn onclick=changePassword()>Change password</button>
      </div>
      <div class=err id=pw-err></div>
      <p class=hint style="margin:12px 0 0">Changes the password for <b>this dashboard</b> (login screen). Your browser stays signed in; other open sessions keep working until they expire — they aren't kicked out.</p>
    </div>

  </section>

  <!-- ───────── ACCOUNTS (browser login) ───────── -->
  <section id=t-accounts class=panel hidden>

    <div class=card>
      <h2>Accounts <span class=n id=acct-n>0</span> <button class="ghost sm" onclick="reviveAll()" style="margin-left:8px;color:var(--ok,#2ea44f);border-color:var(--ok,#2ea44f)">Revive All</button><span class=hint id=cap-mode style="margin-left:auto;font-weight:600;text-transform:none;letter-spacing:0"></span></h2>
      <div id=acct-list><div class=hint>Loading…</div></div>
      <div class=row style="margin-top:14px">
        <input id=a-email type=email autocomplete=off placeholder="chat.z.ai email" style="flex:2;min-width:150px">
        <input id=a-pass type=password autocomplete=new-password placeholder="chat.z.ai password" style="flex:2;min-width:150px">
        <input id=a-note placeholder="note (optional)" style="flex:1;min-width:110px">
        <button id=a-btn onclick=addAcct()>Add account</button>
      </div>
      <div class=err id=a-err></div>
      <p class=hint>Real chat.z.ai credentials (email &amp; password may differ). After adding, hit <b>Login</b> — a headless browser opens below to solve the one-time slide captcha. <b>Add several</b>: the pool rotates least-recently-used and auto-retries the next account on capacity / 5xx / 401 errors.</p>
      <div class=row style="margin-top:8px">
        <input id=a-token placeholder="…or paste a JWT token / the whole signin-response JSON" style="flex:3;min-width:180px">
        <button class=ghost onclick=addToken()>Add by token</button>
      </div>
      <p class=hint style="margin-bottom:0"><b>No captcha — most reliable:</b> log into chat.z.ai in your browser, copy the <code>token</code> (DevTools → Application → Local Storage, or the signin response under Network) and paste it. The token never expires and skips the slider.</p>
    </div>

    <!-- live login session panel (shown only while a login is running) -->
    <div class="card login-panel" id=login-card style=display:none>
      <h2>Login session · <span id=ls-stage style="color:var(--info);text-transform:none;letter-spacing:0"></span></h2>
      <div class=row style="margin-bottom:10px">
        <button id=manbtn class=ghost onclick=toggleManual()>Switch to Manual</button>
        <button class=ghost onclick=doRefresh()>Refresh puzzle</button>
        <button onclick=doSubmit()>Sign in</button>
        <button class=danger onclick=doStop()>Stop</button>
      </div>
      <p class=hint id=man-hint></p>
      <img id=shot draggable=false>
      <div id=slidewrap style="margin-top:12px">
        <input id=slidebar type=range min=0 max=1000 value=0 step=1>
        <p class=hint>Watch the image and <b>drag this bar</b> until the puzzle piece sits in the gap, then release — or in Manual mode <b>drag directly on the image</b> (a single tap sends a click). Grabbing the bar switches to Manual; releasing submits.</p>
      </div>
    </div>

    <div class=card>
      <h2>How the browser login works</h2>
      <div class=doc>
        <ul style="margin:0">
          <li><b>Login</b> launches a real headless Chromium from the server, opens chat.z.ai, and auto-solves the Aliyun slide-puzzle (CV gap-detect + human-like drag).</li>
          <li>If auto-solve struggles, hit <b>Switch to Manual</b> and drag the puzzle piece on the live screenshot yourself, or use the slider bar — then <b>Sign in</b>.</li>
          <li>On success the account's token is captured and added to the rotating pool. Tokens don't expire, so you only do this once per account.</li>
          <li><b>Datacenter-IP note:</b> Aliyun often rejects slider solves from cloud IPs even when pixel-perfect. If login keeps failing, either paste a token (above) or enable a <a onclick="tab('proxies')">residential proxy</a>.</li>
        </ul>
      </div>
    </div>

  </section>

  <!-- ───────── MODELS ───────── -->
  <section id=t-models class=panel hidden>
    <div class=card>
      <h2>Live models <span class=n id=m-count>0</span></h2>
      <div class=mtoolbar>
        <input id=m-search placeholder="🔎 filter models…" oninput=renderModels() style="flex:1;min-width:150px">
      </div>
      <div id=m-body><span class=hint>Loading…</span></div>
      <p class=hint style="margin-top:14px;margin-bottom:0">Tap any model to copy its id, or tap a <span class=vchip>max</span>-style chip to copy that variant (e.g. <code>glm-5.2-max</code>) — handy for clients that can only send a model name. <a onclick="tab('docs')">What the suffixes do →</a><br><span class="ab ab-free">🆓 guest</span> works with no account (anonymous token). <span class="ab ab-acct">🔑 account</span> needs a logged-in account from the Overview tab.</p>
    </div>
  </section>

  <!-- ───────── PROXIES ───────── -->
  <section id=t-proxies class=panel hidden>
    <div class=card>
      <div class=stats style="grid-template-columns:repeat(2,1fr)">
        <div class=stat><b id=px-state>–</b><span>pool status</span></div>
        <div class=stat><b id=px-count>–</b><span>proxies saved</span></div>
      </div>
    </div>
    <div class=card>
      <h2>Outbound proxy pool</h2>
      <p class=hint style="margin-top:0;margin-bottom:12px">Route <b>all</b> chat.z.ai egress — login, completions, captcha — through these proxies to beat the datacenter-IP block. One per line. Empty / unchecked = direct.</p>
      <div class=warnbox>⚠️ Prefer <b>residential</b> proxies. Datacenter IPs (most cheap Webshare lists) often load pages fine but get silently blocked by Aliyun on the real request — <b>Test all proves reachability, not acceptance</b>.</div>
      <textarea id=px-text rows=6 spellcheck=false placeholder="host:port:user:pass&#10;host:port&#10;http://user:pass@host:port&#10;socks5://user:pass@host:port"></textarea>
      <label class=row style="margin-top:13px;cursor:pointer;gap:8px;flex-wrap:nowrap;align-items:center">
        <input type=checkbox id=px-on style="width:auto;flex:none;width:18px;height:18px;accent-color:var(--acc)">
        <span>Use proxy pool for all chat.z.ai traffic <span class=hint>(off = direct connection)</span></span>
      </label>
      <div class=row style="margin-top:14px">
        <button id=px-save onclick=saveProxy()>Save &amp; apply</button>
        <button class=ghost id=px-test onclick=testProxy()>Test all</button>
      </div>
      <div class=err id=px-err></div>
      <div id=px-results style="margin-top:6px"></div>
      <p class=hint style="margin-top:14px;margin-bottom:0">Formats: <code>host:port:user:pass</code> · <code>host:port</code> · <code>scheme://user:pass@host:port</code>. HTTP &amp; SOCKS5 both work. Saving restarts the captcha browser, so in-flight requests may blip for a second.</p>
    </div>
  </section>

  <!-- ───────── EGRESS (relays + unified pool) ───────── -->
  <section id=t-relays class=panel hidden>
    <div class=card>
      <div class=stats style="grid-template-columns:repeat(2,1fr)">
        <div class=stat><b id=rl-state>–</b><span>relay pool</span></div>
        <div class=stat><b id=rl-count>–</b><span>relays saved</span></div>
      </div>
    </div>
    <div class=card>
      <h2>Relay egress pool</h2>
      <p class=hint style="margin-top:0;margin-bottom:12px">chat.z.ai blocks any IP that fires too many calls — so traffic is spread across <b>everything</b>: browser worker tabs, these relays (the same Cloudflare / Vercel / Railway reverse-proxy workers the Gemini service uses), and the server itself, round-robined equally. An IP that gets the HTML block page is cooled down for <b>24h</b> and skipped.</p>
      <textarea id=rl-text rows=6 spellcheck=false placeholder="https://vertex-proxy.your-name.workers.dev&#10;https://vertex-proxy-vercel.vercel.app?key=SECRET&#10;https://vertex-proxy-railway.up.railway.app"></textarea>
      <label class=row style="margin-top:13px;cursor:pointer;gap:8px;flex-wrap:nowrap;align-items:center">
        <input type=checkbox id=rl-on style="width:auto;flex:none;width:18px;height:18px;accent-color:var(--acc)">
        <span>Use relays in the egress pool <span class=hint>(tabs and the server always stay in rotation)</span></span>
      </label>
      <div class=row style="margin-top:14px">
        <button id=rl-save onclick=saveRelays()>Save &amp; apply</button>
        <button class=ghost id=rl-test onclick=testRelays()>Test all</button>
        <button class=ghost onclick=clearCooldowns()>Clear cooldowns</button>
      </div>
      <div class=err id=rl-err></div>
    </div>


    <div class=card>
      <h2>Captcha mint relays <span class=n id=mr-n>off</span></h2>
      <p class=hint style="margin-top:0;margin-bottom:12px">Remote minting: the browser lives on relay hosts (see the <b>mint-relay</b> repo) and this engine fetches params over HTTP — zero browsers here. One URL per line; DB-backed, applies on the next request with no restart. When enabled, the local captcha browser stays down.</p>
      <textarea id=mr-text rows=3 spellcheck=false placeholder="https://mint-relay.onrender.com"></textarea>
      <label class=row style="margin-top:13px;cursor:pointer;gap:8px;align-items:center">
        <input type=checkbox id=mr-on style="width:18px;height:18px;accent-color:var(--acc)">
        <span>Use mint relays (engine goes browserless)</span>
      </label>
      <div class=row style="margin-top:14px">
        <button onclick=saveMintRelays()>Save &amp; apply</button>
        <button class=ghost id=mr-test onclick=testMintRelays()>Test mint</button>
      </div>
      <div class=err id=mr-err></div>
      <div id=rl-results style="margin-top:6px"></div>
      <p class=hint style="margin-top:14px;margin-bottom:0">One relay URL per line; append <code>?key=SECRET</code> if the relay has <code>PROXY_KEY</code> set. Each relay must allowlist <code>chat.z.ai</code> (and <code>api.ipify.org</code> for the test). Test fetches ipify <b>through</b> the relay, so it shows the exact IP chat.z.ai will see from it.</p>
    </div>
    <div class=card>
      <h2>Tor egress pool <span class=n id=tr-n>off</span></h2>
      <p class=hint style="margin-top:0;margin-bottom:12px">A local Tor daemon's SOCKS port gives every username:password pair its <b>own circuit</b> — own exit IP — so N credentials act like N rotating proxies (and exits change again whenever Tor rebuilds circuits). Tor circuits join tabs/relays in the same round-robin. Tor Browser's SOCKS port is <code>9150</code>; a standalone <code>tor</code> daemon defaults to <code>9050</code>.</p>
      <div class=row style="gap:8px;flex-wrap:wrap">
        <input id=tr-host placeholder="127.0.0.1" style="width:130px">
        <input id=tr-port placeholder="9050" style="width:80px" inputmode=numeric>
        <input id=tr-circuits placeholder="4" style="width:90px" inputmode=numeric title="isolated circuits (exit IPs)">
      </div>
      <label class=row style="margin-top:13px;cursor:pointer;gap:8px;align-items:center">
        <input type=checkbox id=tr-on style="width:18px;height:18px;accent-color:var(--acc)">
        <span>Use Tor circuits in the egress pool</span>
      </label>
      <div class=row style="margin-top:14px">
        <button id=tr-save onclick=saveTor()>Save &amp; apply</button>
        <button class=ghost id=tr-test onclick=testTor()>Test circuits</button>
      </div>
      <div class=err id=tr-err></div>
      <div id=tr-results style="margin-top:6px"></div>
    </div>
    <div class=card>
      <h2>Tor relays <span class=n id=trl-n>off</span></h2>
      <p class=hint style="margin-top:0;margin-bottom:12px">External tor-relay deployments (the standalone tor-relay repo on Render / PandaStack — platforms whose policies allow Tor). Every request leaves through a <b>fresh Tor exit IP</b>; they speak the same relay interface and join the same rotation, but are configured separately from regular relays so the two pools toggle independently. One URL per line; append <code>?key=SECRET</code> if the relay sets <code>PROXY_KEY</code>.</p>
      <textarea id=trl-text rows=4 spellcheck=false placeholder="https://tor-relay-1.onrender.com?key=SECRET&#10;https://tor-relay.pandastack.app"></textarea>
      <label class=row style="margin-top:13px;cursor:pointer;gap:8px;align-items:center">
        <input type=checkbox id=trl-on style="width:18px;height:18px;accent-color:var(--acc)">
        <span>Use tor relays in the egress pool</span>
      </label>
      <label class=row style="margin-top:10px;cursor:pointer;gap:8px;align-items:center">
        <input type=checkbox id=trl-lock style="width:18px;height:18px;accent-color:var(--warn,#d29922)" onchange=toggleTorLock()>
        <span><b>Tor-lock</b> — route ALL traffic through tor relays only <span class=hint>(no fallback to tabs/relays/direct — your IP never touches z.ai)</span></span>
      </label>
      <div class=row style="margin-top:12px;gap:16px;flex-wrap:wrap;align-items:center">
        <label class=row style="gap:6px;align-items:center;cursor:pointer"><span style="white-space:nowrap">Max retries per tor relay</span><input id=trl-retries type=number min=0 max=10 value=2 style="width:60px"></label>
        <label class=row style="gap:8px;align-items:center;cursor:pointer">
          <input type=checkbox id=trl-nocd style="width:18px;height:18px;accent-color:var(--acc)">
          <span>No cooldown <span class=hint>(a blocked exit just gets a fresh circuit — relay never sits out)</span></span>
        </label>
      </div>
      <div class=row style="margin-top:14px">
        <button id=trl-save onclick=saveTorRelays()>Save &amp; apply</button>
        <button class=ghost id=trl-test onclick=testTorRelays()>Test all</button>
      </div>
      <div class=err id=trl-err></div>
      <div id=trl-results style="margin-top:6px"></div>
    </div>
    <div class=card>
      <h2>Egress status <span class=n id=eg-n>0</span></h2>
      <div id=eg-list><div class=hint>Loading…</div></div>
      <p class=hint style="margin:12px 0 0">Every candidate the rotation can use right now. <b>🟢 ready</b> · <b style="color:var(--warn,#d29922)"> cooldown</b> = this IP drew the block page; it sits out for the time shown (tap <b>Clear cooldowns</b> to force it back). Per candidate, <b>N req · M err</b> = lifetime requests served through it / errors it hit (hover an err count for the last error).</p>
    </div>
  </section>

  <!-- ───────── STATS ───────── -->
  <section id=t-stats class=panel hidden>
    <div class=card>
      <h2>Usage <span class=n id=st-uptime>–</span></h2>
      <div class=stats>
        <div class=stat><b id=st-req>–</b><span>requests</span></div>
        <div class=stat><b id=st-err>–</b><span>errors</span></div>
        <div class=stat><b id=st-tin>–</b><span>input tokens</span></div>
        <div class=stat><b id=st-tout>–</b><span>output tokens</span></div>
      </div>
      <div class=stats style="margin-top:12px">
        <div class=stat><b id=st-tools>–</b><span>tool calls</span></div>
        <div class=stat><b id=st-cd>–</b><span>coding (cd:) reqs</span></div>
        <div class=stat><b id=st-search>–</b><span>web-search reqs</span></div>
        <div class=stat><b id=st-lat>–</b><span>avg latency</span></div>
      </div>
      <p class=hint style="margin:12px 0 0">Counted in-memory as requests stream — zero added latency — and snapshotted to the DB every 30s so numbers survive restarts. Errors are upstream failures after all retries.</p>
    </div>

    <div class=card>
      <h2>By model</h2>
      <div id=st-models><div class=hint>Loading…</div></div>
    </div>

    <div class=card>
      <h2>Tool calls <span class=n id=st-tcalls>0</span></h2>
      <div id=st-toollist><div class=hint>Loading…</div></div>
    </div>

    <div class=card>
      <h2>Errors by type</h2>
      <div id=st-errors><div class=hint>Loading…</div></div>
    </div>

    <div class=card>
      <h2>By day</h2>
      <div id=st-days><div class=hint>Loading…</div></div>
    </div>
  </section>

  <!-- ───────── DEBUG ───────── -->
  <section id=t-debug class=panel hidden>
    <div class=card>
      <h2>Flow tracer <span class=n id=dbg-state>off</span></h2>
      <p class=hint style="margin:0 0 12px">Byte-level record of every cd: request: what the client sent, the raw upstream stream, the parser decisions (and rejects), and the chunks returned. Toggle it on, reproduce a failure in your client (opencode/ZCode), then read the log — the exact record where things went wrong will be here.</p>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <button id=dbg-toggle onclick="toggleDebug()">Turn ON</button>
        <button class=ghost onclick="loadDebug()">Refresh</button>
        <button class=ghost onclick="clearDebug()">Clear</button>
        <select id=dbg-kind onchange="loadDebug()" style="padding:8px">
          <option value="">all kinds</option>
          <option value=request>request</option>
          <option value=upstream>upstream</option>
          <option value=parser>parser</option>
          <option value=parser_reject>parser_reject</option>
          <option value=out>out</option>
        </select>
        <span class=hint id=dbg-count></span>
      </div>
    </div>
    <div class=card>
      <h2>Always-tool fallback <span class=n id=fb-state>off</span></h2>
      <p class=hint style="margin:0 0 12px">When ON, a cd: response that ends with <b>no</b> tool call gets a synthetic <code>_no_tool_call</code> nudge injected — the harness feeds it back and the model re-emits its call, so the agent loop can't die silently. Escalating: 1st miss = hard nudge, 2nd = "emit the call OR declare finished", 3rd+ = passed through raw (never spins forever). Persisted in the DB, applies from the next request.</p>
      <div style="display:flex;gap:8px;align-items:center">
        <button id=fb-toggle onclick="toggleFallback()">Turn ON</button>
        <span class=hint>kills the "model forgot to tool call" failure mode</span>
      </div>
    </div>
    <div class=card>
      <h2>Records <span class=n id=dbg-n>0</span></h2>
      <div id=dbg-list style="max-height:60vh;overflow:auto;font-family:ui-monospace,Consolas,monospace;font-size:12.5px;line-height:1.5"></div>
    </div>
  </section>

  <!-- ───────── PROMPTS ───────── -->
  <section id=t-prompts class=panel hidden>
    <div class=card>
      <h2>Add a prompt injection</h2>
      <p class=hint style="margin:0 0 12px">Spliced into every matching request before it goes upstream — any length, any role, any position. Use it to tell the model what circumstances it's running in (e.g. “you are behind a proxy wrapper with no native tool calling — be strict about tool-call format”) or anything else.</p>
      <div class=kv style="grid-template-columns:auto 1fr">
        <div class=k>Name</div>
        <div><input id=pr-name placeholder="optional label" style="width:100%"></div>
        <div class=k>Role</div>
        <div><select id=pr-role style="width:100%">
          <option value=user>user — instruction from the user side</option>
          <option value=assistant>assistant — model "remembers" saying it</option>
          <option value=system>system — high-authority instruction</option>
        </select></div>
        <div class=k>Position</div>
        <div><select id=pr-pos style="width:100%">
          <option value=after_system>after the system prompt</option>
          <option value=start>very start of the conversation</option>
          <option value=before_last_user>just before the latest user message</option>
          <option value=end>very end (last word)</option>
        </select></div>
        <div class=k>Model filter</div>
        <div><input id=pr-filter placeholder="substring, e.g. cd:glm-5.3 — empty = all models" style="width:100%"></div>
        <div class=k>Content</div>
        <div><textarea id=pr-content rows=6 placeholder="Prompt text — any length…" style="width:100%;min-height:120px"></textarea></div>
      </div>
      <div style="margin-top:12px;display:flex;gap:8px">
        <button onclick=addPrompt()>Add prompt</button>
        <button class=ghost onclick=fillExamplePrompt()>Fill example (proxy-awareness)</button>
      </div>
    </div>

    <div class=card>
      <h2>Configured prompts <span class=n id=pr-n>0</span></h2>
      <div id=pr-list><div class=hint>Loading…</div></div>
      <p class=hint style="margin:12px 0 0">Applied in position order (start → after_system → before_last_user → end); within the same position, oldest first. Toggle, edit, or delete anytime — takes effect on the next request, no restart.</p>
    </div>
  </section>

  <!-- ───────── DOCS ───────── -->
  <!-- SETTINGS -->
  <section id=t-settings class=panel hidden>

    <div class=card>
      <h2>Factory control <span class=n id=fc-mode-badge>on</span></h2>
      <p class=hint style="margin:0 0 12px">The FeiLin captcha factory: one browser harvest per ~100 min anchors trust; everything after is browserless mints. Control it live — no restart needed.</p>
      <div class=stats style="margin-bottom:14px">
        <div class=stat><b id=fc-queue>–</b><span>queue / target</span></div>
        <div class=stat><b id=fc-session>–</b><span>session age (min)</span></div>
        <div class=stat><b id=fc-mints>–</b><span>mints / fails</span></div>
        <div class=stat><b id=fc-harvests>–</b><span>harvests / fails</span></div>
      </div>
      <div class=row style="gap:8px;flex-wrap:wrap;margin-bottom:12px">
        <label class=row style="gap:6px;align-items:center;cursor:pointer"><input type=radio name=fc-mode value=on checked> <b>On</b></label>
        <label class=row style="gap:6px;align-items:center;cursor:pointer"><input type=radio name=fc-mode value=no_harvest> <b>Stop harvesting</b></label>
        <label class=row style="gap:6px;align-items:center;cursor:pointer"><input type=radio name=fc-mode value=off> <b>Factory off</b></label>
      </div>
      <p class=hint style="margin:0 0 10px"><b>On</b> — normal harvest + mint. <b>Stop harvesting</b> — keep serving from the old harvested session/queue; when it gives F001, hold for the retry delay, then retry (no new Playwright harvests unless you switch back On). <b>Factory off</b> — factory serves nothing; every mint falls to the other sources.</p>
      <div class=row style="gap:16px;flex-wrap:wrap;margin-bottom:12px">
        <label class=row style="gap:6px;align-items:center"><span style="white-space:nowrap">Harvest retry delay (s)</span><input id=fc-delay type=number min=15 max=3600 value=120 style="width:90px"></label>
        <label class=row style="gap:6px;align-items:center"><span style="white-space:nowrap">Burst meter</span><input id=fc-burst type=number min=0 max=60 value=0 style="width:70px"><span class=hint>extra queue capacity for peaks</span></label>
        <label class=row style="gap:6px;align-items:center;cursor:pointer"><input id=fc-tor type=checkbox> <span style="white-space:nowrap">Harvest via tor</span><span class=hint>fresh exit IP per harvest</span></label>
      </div>
      <p class=hint id=fc-hold-note style="margin:0 0 12px"></p>
      <div class=row>
        <button onclick=saveFactoryCtl()>Save &amp; apply</button>
        <button class=ghost onclick=forceHarvest()>Force harvest now</button>
        <button class=ghost onclick=loadFactoryCtl()>Refresh status</button>
      </div>
      <div class=err id=fc-err></div>
    </div>

    <div class=card>
      <h2>Captcha sources <span class=n id=cs-n>5</span></h2>
      <p class=hint style="margin:0 0 12px">Every captcha mint source, in TRY order — reorder, halt, or slow (delay before use). Applies instantly to every new mint. A halted source is skipped entirely; slowing one delays it so the next source gets the traffic.</p>
      <div id=cs-list><span class=hint>Loading…</span></div>
      <div class=row style="margin-top:12px">
        <button onclick=saveCaptchaSources()>Save &amp; apply</button>
        <button class=ghost onclick=loadCaptchaSources()>Refresh</button>
      </div>
      <div class=err id=cs-err></div>
    </div>

    <div class=card>
      <h2>Retry &amp; error rules</h2>
      <p class=hint style="margin-top:0;margin-bottom:12px">When an upstream error matches any pattern below, the proxy rotates to the next account after the configured delay. One pattern per line (substring, case-insensitive). Empty = disabled.</p>
      <textarea id=rs-patterns rows=5 spellcheck=false placeholder="INTERNAL_ERROR&#10;rate limit&#10;quota exhausted"></textarea>
      <div class=row style="margin-top:14px;gap:16px">
        <label class=row style="gap:6px;align-items:center;cursor:pointer"><span style="white-space:nowrap">Retry delay (ms)</span><input id=rs-delay type=number min=0 max=10000 value=500 style="width:80px"></label>
        <label class=row style="gap:6px;align-items:center;cursor:pointer"><span style="white-space:nowrap">Auto-pause after</span><input id=rs-threshold type=number min=1 max=100 value=5 style="width:60px"><span>consecutive errors</span></label>
      </div>
      <div class=row style="margin-top:14px">
        <button onclick=saveRetrySettings()>Save &amp; apply</button>
        <button class=ghost onclick=forceHarvest()>Force FeiLin harvest</button>
        <button class=danger onclick=killMinters()>Kill all minter tabs</button>
        <span class=hint id=kill-note>force-reconnects public /minter tabs (clears F011 loops)</span>
      </div>
      <div class=err id=rs-err></div>
      <p class=hint id=rs-note style="margin:8px 0 0">Matched errors now <b>rotate</b> even when they'd otherwise bubble straight to the client — the box is authoritative.</p>
    </div>
    <div class=card>
      <h2>Last errors <span class=n id=le-n>0</span> <button class="ghost sm" onclick=loadRecentErrors() style="margin-left:auto">Refresh</button></h2>
      <p class=hint style="margin:0 0 10px">The 5 most recent upstream errors (newest first). Click one to append it to the retry box above, then Save &amp; apply.</p>
      <div id=le-list><span class=hint>Loading…</span></div>
    </div>
    <div class=card><h2>Egress pool status</h2><div id=eg-status><span class=hint>Loading...</span></div></div>
  </section>

  <section id=t-docs class=panel hidden>
    <div class="card doc">
      <h2>Documentation</h2>

      <h3>Quick start</h3>
      <p>Point any OpenAI-compatible client at <code id=doc-base>/v1</code>. The API key is only enforced if you set <code>GLM2API_KEYS</code>; otherwise any value works.</p>
      <div class=pre data-copy="curl BASE/chat/completions -H 'content-type: application/json' -d '{&quot;model&quot;:&quot;glm-4.7&quot;,&quot;messages&quot;:[{&quot;role&quot;:&quot;user&quot;,&quot;content&quot;:&quot;hi&quot;}]}'" id=doc-curl>tap to copy a ready-to-run curl</div>

      <h3>Models &amp; tiers</h3>
      <ul>
        <li><span class="ab ab-free">🆓 guest</span> — <code>glm-4.7</code> works with an auto-minted anonymous token, no account needed.</li>
        <li><span class="ab ab-acct">🔑 account</span> — <code>glm-5.2</code>, <code>GLM-5.1</code> and the rest need a logged-in account (add one in <a onclick="tab('overview')">Overview</a>).</li>
      </ul>
      <p>Unknown / retired ids are auto-resolved to the closest live model, so fixed client presets keep working across upstream lineup changes. Each model is also listed with its <a onclick="tab('docs')">suffix variants</a> in <code>/v1/models</code>, so dropdown-only clients can pick them.</p>

      <h3>Controlling reasoning &amp; search</h3>
      <p>Thinking is <b>on by default</b>. Steer it from the request body:</p>
      <ul>
        <li><code>"enable_thinking": false</code> — skip reasoning, answer directly.</li>
        <li><code>"reasoning_effort": "high" | "max"</code> — depth of the thinking pass. Upstream accepts <b>only these two</b> (there is no low/medium), and only on <code>glm-5.2</code>.</li>
        <li><code>"web_search": true</code> — let the model search the web.</li>
      </ul>

      <h3>Model-id suffixes <span class=n>for clients that can't set body fields</span></h3>
      <p>Some frontends (Janitor AI, character-card sites, fixed presets) send <b>only a model name</b> — no way to add body fields. So the same controls are available as suffixes on the id:</p>
      <ul>
        <li><code>-nothink</code> — thinking off, answer directly.</li>
        <li><code>-think</code> — thinking on, upstream's own depth.</li>
        <li><code>-high</code> / <code>-max</code> — thinking on at that depth.</li>
        <li><code>-search</code> / <code>-nosearch</code> — web search on/off.</li>
      </ul>
      <p>Chain them in any order — <code>glm-5.2-max-search</code> is thinking at max depth <i>with</i> search. Search and thinking work together (that's what chat.z.ai's own UI does). On a conflicting pair the <b>last one wins</b>, so <code>glm-5.2-max-nothink</code> ends up with thinking off.</p>
      <div class=pre data-copy="glm-5.2-max-search">glm-5.2-max-search</div>
      <p>A <b>bare id</b> (<code>glm-5.2</code>) sends no overrides at all, so z.ai's own defaults apply. A suffix <b>beats</b> the request body, since it's the more deliberate signal. Suffixes a model can't honour are dropped rather than sent upstream — only <code>glm-5.2</code> supports <code>-high</code>/<code>-max</code>, so <code>GLM-5.1-max</code> is simply thinking-on.</p>

      <h3>🧠 Coding mode (<code>cd:</code> prefix)</h3>
      <p>Prepend <code>cd:</code> to any model id to activate the <b>client-side tool-calling bridge</b> — the model is instructed to emit function calls as JSON, and the proxy converts them into OpenAI <code>tool_calls</code> deltas:</p>
      <ul>
        <li><code>cd:glm-5.3-max</code> — coding mode with max reasoning effort</li>
        <li><code>cd:glm-4.7</code> — coding mode with a legacy model</li>
        <li><code>cd:glm-5.3-max-search</code> — coding + web search (both coexist)</li>
      </ul>
      <div class=pre data-copy="cd:glm-5.3-max">cd:glm-5.3-max</div>
      <p>Send an OpenAI <code>tools</code> array in the request body, and the model will emit a JSON tool call — which the proxy parses and streams as a proper <code>tool_calls</code> delta. <b>Your client executes the tool</b> and sends the result back as <code>role:"tool"</code> — the proxy folds it into the next turn. No server-side sandbox, no workspace quotas, no captcha for tool calls. Works with <b>ZCode, Cline, Aider, LibreChat</b> or any OpenAI-compatible tool-calling client.</p>
      <p>Without <code>tools</code>, <code>cd:</code> still injects a coding-tuned system prompt — useful for plain code-assistant turns.</p>

      <h3>System prompts</h3>
      <p>chat.z.ai silently <b>drops</b> <code>role:"system"</code> messages. The proxy fixes this automatically: all system messages are concatenated and <b>folded into the first user turn</b>, so your instructions are actually obeyed. No client change needed.</p>

      <h3>Auto account rotation</h3>
      <p>On a transient upstream error — <b>“at capacity”</b>, a 5xx, or a 401 — the proxy silently rotates to the next account and re-fires the same request, walking the whole pool (then one retry of the starter) before giving up. The first account that responds wins. An <b>IP-flag / unknown error bubbles straight back</b> instead, so you know to swap the proxy.</p>

      <h3>Unlimited context</h3>
      <p>Long conversations are sent normally; the proxy streams reasoning + content + usage back in OpenAI shape (both streaming and non-streaming).</p>
    </div>
  </section>

  <p class=hint style="text-align:center;opacity:.6;margin-top:8px">Completions run on a guest/registered token + a headless-browser captcha mint · system prompts auto-fold into the first user turn</p>
</div>

<script>
var API='/admin/api';
function $(id){ return document.getElementById(id); }
var AUTH_REQUIRED=false;

/* ---- tabs ---- */
// draggable tab bar: overflow-x scroll + mouse drag to pan. New tabs just
// work — no layout math, the bar scrolls instead of squeezing.
(function(){
  var bar=document.querySelector('.tabs');
  if(!bar) return;
  var down=false, startX=0, startLeft=0, moved=0;
  bar.addEventListener('mousedown', function(e){
    if(e.target.closest('.tab')) { return; }  // buttons keep their click
    down=true; moved=0; startX=e.pageX; startLeft=bar.scrollLeft;
    bar.classList.add('dragging');
  });
  bar.addEventListener('mousemove', function(e){
    if(!down) return;
    var dx=e.pageX-startX; moved=Math.abs(dx);
    if(moved>4) bar.scrollLeft=startLeft-dx;
  });
  ['mouseleave','mouseup'].forEach(function(ev){
    bar.addEventListener(ev, function(){ down=false; bar.classList.remove('dragging'); });
  });
  // touch drag for mobile
  var tX=0, tL=0;
  bar.addEventListener('touchstart', function(e){ tX=e.touches[0].pageX; tL=bar.scrollLeft; }, {passive:true});
  bar.addEventListener('touchmove', function(e){ bar.scrollLeft=tL-(e.touches[0].pageX-tX); }, {passive:true});
  // wheel: horizontal scroll on vertical wheel over the bar
  bar.addEventListener('wheel', function(e){
    if(Math.abs(e.deltaY)>Math.abs(e.deltaX)){ bar.scrollLeft+=e.deltaY; e.preventDefault(); }
  }, {passive:false});
  // drag ON a tab: distinguish click vs drag (moved>5px = drag, don't switch)
  bar.addEventListener('click', function(e){
    if(moved>5){ e.preventDefault(); e.stopPropagation(); }
  }, true);
})();

function tab(name){
  ['overview','accounts','models','proxies','relays','stats','debug','prompts','docs','settings'].forEach(function(n){
    var p=$('t-'+n); if(p) p.hidden=(n!==name);
  });
  if(name==='proxies') loadProxy();
  if(name==='relays'){ loadRelays(); loadMintRelays(); loadTor(); loadTorRelays(); }
  if(name==='stats') loadStats();
  if(name==='debug'){ loadDebug(); loadFallback(); }
  if(name==='prompts') loadPrompts();
  if(name==='settings'){ loadRetrySettings(); loadRecentErrors(); loadFactoryCtl(); loadCaptchaSources(); }
  var tabs=document.querySelectorAll('.tab');
  for(var i=0;i<tabs.length;i++) tabs[i].classList.toggle('on', tabs[i].getAttribute('data-t')===name);
  window.scrollTo({top:0,behavior:'smooth'});
}

/* ---- stats ---- */
function fmtTok(n){ n=+n||0; if(n>=1e9) return (n/1e9).toFixed(1)+'B'; if(n>=1e6) return (n/1e6).toFixed(1)+'M'; if(n>=1e3) return (n/1e3).toFixed(1)+'k'; return String(n); }
var _statsTimer=null;
async function loadStats(){
  if(_statsTimer) clearInterval(_statsTimer);
  loadStatsOnce();
  _statsTimer=setInterval(loadStatsOnce,5000);
}
async function loadStatsOnce(){
  try{
   var r=await fetch(API+'/stats'); if(r.status===401){ location.reload(); return; }
   var d=await r.json(); if(!d.ok) return; var s=d.stats, t=s.totals;
   $('st-uptime').textContent='uptime '+t.uptime_hours+'h';
   $('st-req').textContent=fmtTok(t.requests);
   $('st-err').textContent=fmtTok(t.errors);
   $('st-tin').textContent=fmtTok(t.input_tokens);
   $('st-tout').textContent=fmtTok(t.output_tokens);
   $('st-tools').textContent=fmtTok(t.tool_calls);
   $('st-cd').textContent=fmtTok(t.coding_requests);
   $('st-search').textContent=fmtTok(t.web_search_requests);
   $('st-lat').textContent=t.avg_latency_ms>=1000? (t.avg_latency_ms/1000).toFixed(1)+'s' : Math.round(t.avg_latency_ms)+'ms';
   /* by-model rows */
   var ms=Object.entries(s.by_model||{});
   $('st-models').innerHTML = ms.length? ms.map(function(m){
     return '<div class=kv><div class=k>'+esc(m[0])+'</div><div class=v>'
       +fmtTok(m[1].requests)+' req · '+fmtTok(m[1].errors)+' err · '
       +fmtTok(m[1].input_tokens)+' in / '+fmtTok(m[1].output_tokens)+' out'
       +(m[1].tool_calls?' · '+fmtTok(m[1].tool_calls)+' calls':'')+'</div></div>';
   }).join('') : '<div class=hint>No requests yet.</div>';
   /* tools leaderboard */
   var ts=Object.entries(s.tools_by_name||{});
   $('st-tcalls').textContent=fmtTok(t.tool_calls);
   $('st-toollist').innerHTML = ts.length? ts.map(function(x){
     return '<div class=kv><div class=k>'+esc(x[0])+'</div><div class=v>'+fmtTok(x[1])+' calls</div></div>';
   }).join('') : '<div class=hint>No tool calls yet.</div>';
   /* errors */
   var es=Object.entries(s.errors_by_type||{});
   $('st-errors').innerHTML = es.length? es.map(function(x){
     return '<div class=kv><div class=k>'+esc(x[0])+'</div><div class=v>'+fmtTok(x[1])+'</div></div>';
   }).join('') : '<div class=hint>No errors 🎉</div>';
   /* by-day */
   var ds=Object.entries(s.by_day||{});
   $('st-days').innerHTML = ds.length? ds.map(function(x){
     return '<div class=kv><div class=k>'+esc(x[0])+'</div><div class=v>'
       +fmtTok(x[1].requests)+' req · '+fmtTok(x[1].errors)+' err · '
       +fmtTok(x[1].input_tokens)+' in / '+fmtTok(x[1].output_tokens)+' out'
       +(x[1].tool_calls?' · '+fmtTok(x[1].tool_calls)+' calls':'')+'</div></div>';
   }).join('') : '<div class=hint>No history yet.</div>';
  }catch(e){ /* keep last good render on transient fetch errors */ }
}

/* ---- prompts ---- */
async function loadPrompts(){
  try{
    var r=await fetch(API+'/prompts'); if(r.status===401){ location.reload(); return; }
    var d=await r.json(); if(!d.ok) return;
    window._prompts=d.prompts||[];
    $('pr-n').textContent=window._prompts.length;
    $('pr-list').innerHTML = window._prompts.length? window._prompts.map(function(p){
      var pos={start:'start',after_system:'after system',before_last_user:'before last user',end:'end'}[p.position]||p.position;
      return '<div class=kv style="grid-template-columns:1fr auto">'
        +'<div><b>'+esc(p.name||('prompt #'+p.id))+'</b> <span class=badge>b-'+esc(p.role)+'</span> '
        +'<span class=hint>· '+esc(p.role)+' · '+esc(pos)
        +(p.model_filter?' · models containing <code>'+esc(p.model_filter)+'</code>':'')
        +' · '+(p.enabled?'<b style="color:var(--ok)">on</b>':'off')+'</span>'
        +'<div class=hint style="margin-top:4px;white-space:pre-wrap;max-height:72px;overflow:auto">'+esc(p.content_head||p.content||'')+'</div></div>'
        +'<div style="white-space:nowrap">'
        +'<button class=ghost onclick="editPrompt('+p.id+')">edit</button> '
        +'<button class=ghost onclick="togglePrompt('+p.id+','+(p.enabled?'false':'true')+')">'+(p.enabled?'disable':'enable')+'</button> '
        +'<button class=ghost onclick="delPrompt('+p.id+')">delete</button>'
        +'</div></div>';
    }).join('') : '<div class=hint>No prompts configured — add one above.</div>';
  }catch(e){}
}
async function addPrompt(){
  var content=$('pr-content').value.trim();
  if(!content){ toast('Content is required'); return; }
  var body={name:$('pr-name').value.trim(), content:content, role:$('pr-role').value,
            position:$('pr-pos').value, model_filter:$('pr-filter').value.trim()};
  var r=await fetch(API+'/prompts',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  var d=await r.json();
  if(d.ok){ $('pr-name').value=''; $('pr-content').value=''; $('pr-filter').value=''; toast('Prompt added ✓'); loadPrompts(); }
  else toast('Error: '+(d.error||'failed'));
}

function fillExamplePrompt(){
  $('pr-name').value='proxy-awareness';
  $('pr-role').value='user';
  $('pr-pos').value='after_system';
  $('pr-filter').value='cd:';
  $('pr-content').value="You are running through an OpenAI-compatibility proxy wrapper: you have NO native tool-calling. Tools are compiled into your prompt and your tool calls are parsed from your text output. Cope with it: (1) emit every tool call in the exact format taught in the system prompt, never wrapped in markdown fences; (2) NEVER announce a tool call without emitting it in the same response; (3) never end your turn with only text while work remains — an unfinished tool call abandons the task; (4) if you notice your calls not executing, re-emit them strictly formatted rather than narrating.";
  toast('Example filled — review, then Add');
}
async function togglePrompt(id,on){
  await fetch(API+'/prompts/'+id,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:on})});
  loadPrompts();
}
async function delPrompt(id){
  if(!confirm('Delete this prompt?')) return;
  await fetch(API+'/prompts/'+id,{method:'DELETE'});
  loadPrompts();
}

/* ---- debug log ---- */
var _dbgTimer=null;
async function toggleDebug(){
  var on = $('dbg-state').textContent !== 'on';
  var r=await fetch(API+'/debuglog',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({on:on})});
  var d=await r.json(); if(d.ok){ renderDebugState(d.enabled); if(d.enabled) loadDebug(); }
}
function renderDebugState(on){
  $('dbg-state').textContent = on ? 'on' : 'off';
  $('dbg-state').style.color = on ? 'var(--ok,#2ea44f)' : 'var(--mut,#8b949e)';
  $('dbg-toggle').textContent = on ? 'Turn OFF' : 'Turn ON';
}
async function loadDebug(){
  try{
    var knd = $('dbg-kind').value;
    var url = API+'/debuglog?last=400' + (knd ? '&kind='+knd : '');
    var r=await fetch(url); if(r.status===401){ location.reload(); return; }
    var d=await r.json(); if(!d.ok) return;
    renderDebugState(d.debug.enabled);
    $('dbg-count').textContent = d.debug.total + ' records' + (d.debug.dropped_while_off ? ' (' + d.debug.dropped_while_off + ' dropped while off)' : '');
    $('dbg-n').textContent = d.debug.returned;
    var colors = {request:'#58a6ff', upstream:'#8b7cff', parser:'#2ea44f', parser_reject:'#f85149', out:'#d29922'};
    $('dbg-list').innerHTML = (d.debug.records||[]).map(function(l){
      try{
        var rec = JSON.parse(l);
        var col = colors[rec.kind] || 'var(--mut,#8b949e)';
        var body = Object.keys(rec).filter(function(k){return k!=='t'&&k!=='kind';}).map(function(k){
          return k+'='+ (typeof rec[k]==='object' ? JSON.stringify(rec[k]) : String(rec[k]));
        }).join(' ');
        return '<div style="padding:2px 0;border-bottom:1px solid rgba(48,54,61,.4)"><span style="color:var(--mut)">'+new Date(rec.t*1000).toLocaleTimeString()+'</span> <b style="color:'+col+'">'+esc(rec.kind)+'</b> '+esc(body)+'</div>';
      }catch(e){ return '<div>'+esc(l)+'</div>'; }
    }).join('') || '<div class=hint>No records. Turn the tracer ON, run a request, refresh.</div>';
  }catch(e){}
}
async function clearDebug(){
  await fetch(API+'/debuglog',{method:'DELETE'});
  loadDebug();
}

/* ---- always-tool fallback ---- */
async function toggleFallback(){
  var on = $('fb-state').textContent !== 'on';
  var r=await fetch(API+'/fallback',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({on:on})});
  var d=await r.json(); if(d.ok) renderFallback(d.enabled);
}
function renderFallback(on){
  $('fb-state').textContent = on ? 'on' : 'off';
  $('fb-state').style.color = on ? 'var(--ok,#2ea44f)' : 'var(--mut,#8b949e)';
  $('fb-toggle').textContent = on ? 'Turn OFF' : 'Turn ON';
}
async function loadFallback(){
  try{
    var r=await fetch(API+'/fallback'); if(r.status===401){ location.reload(); return; }
    var d=await r.json(); if(d.ok) renderFallback(d.enabled);
  }catch(e){}
}
function editPrompt(id){
  var p=(window._prompts||[]).find(function(x){return x.id===id;});
  if(!p) return;
  $('pr-name').value=p.name||''; $('pr-role').value=p.role||'user';
  $('pr-pos').value=p.position||'after_system';
  $('pr-filter').value=p.model_filter||''; $('pr-content').value=p.content||p.content_head||'';
  toast('Loaded into the form — edit, delete the old one below, then Add');
  window.scrollTo({top:0,behavior:'smooth'});
}

/* ---- retry settings ---- */
async function loadRetrySettings(){
  try{
    var r=await fetch(API+'/retry-settings'); if(r.status===401){ location.reload(); return; }
    var d=await r.json(); if(!d.ok) return;
    $('rs-patterns').value=d.retry_patterns||'';
    $('rs-delay').value=d.retry_delay_ms||500;
    $('rs-threshold').value=d.auto_pause_threshold||5;
    loadEgressStatus();
  }catch(e){}
}
async function saveRetrySettings(){
  var r=await fetch(API+'/retry-settings',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({retry_patterns:$('rs-patterns').value,retry_delay_ms:parseInt($('rs-delay').value)||500,auto_pause_threshold:parseInt($('rs-threshold').value)||5})});
  var d=await r.json(); if(d.ok) toast('Saved'); else $('rs-err').textContent=d.error||'failed';
}
async function pauseAcct(id){ await fetch(API+'/accounts/'+id+'/pause',{method:'POST'}); toast('Paused'); refresh(); }
async function resumeAcct(id){ await fetch(API+'/accounts/'+id+'/resume',{method:'POST'}); toast('Resumed'); refresh(); }
async function reviveAcct(id){ var r=await fetch(API+'/accounts/'+id+'/revive',{method:'POST'}); var d=await r.json(); toast(d.ok?'Revived ✓':(d.error||'failed')); refresh(); }
async function reviveAll(){ if(!confirm('Revive ALL dead/paused accounts that still hold tokens?'))return; var r=await fetch(API+'/accounts/revive-all',{method:'POST'}); var d=await r.json(); toast(d.ok?('Revived '+d.revived+' accounts ✓'):'failed'); refresh(); }
async function loadEgressStatus(){
  try{
    var r=await fetch(API+'/egress-status'); if(r.status===401){ location.reload(); return; }
    var d=await r.json(); if(!d.ok) return;
    $('eg-status').innerHTML=(d.egress||[]).map(function(e){var cl=e.cooldown_left>0?'var(--warn,#d29922)':'var(--ok,#2ea44f)';var st=e.cooldown_left>0?('cooled '+Math.ceil(e.cooldown_left/60)+'min'):'active';var cnt=(e.reqs||e.errs)?(' · '+e.reqs+' req'+(e.errs?(' / '+e.errs+' err'):'')):'';return '<div style="padding:4px 0"><b>'+esc(e.kind)+'</b> · '+esc(e.key)+cnt+' · <span style="color:'+cl+'">'+st+'</span></div>';}).join('')||'<span class=hint>None</span>';
  }catch(e){}
}

async function changePassword(){
  var errBox=$('pw-err'); errBox.textContent='';
  var btn=$('pw-btn'); btn.disabled=true;
  try{
    var r=await fetch(API+'/password',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({current:$('pw-cur').value,password:$('pw-new').value})});
    var d=await r.json();
    if(d.ok){ $('pw-cur').value=''; $('pw-new').value=''; toast('Password changed ✓'); }
    else errBox.textContent=d.error||'failed';
  }catch(e){ errBox.textContent='network error'; }
  btn.disabled=false;
}

async function forceHarvest(){
  var r=await fetch(API+'/factory/refresh',{method:'POST'});
  var d=await r.json();
  if(d.ok) toast('FeiLin harvest triggered ✓'); else toast('force harvest: '+(d.error||'failed'));
  loadFactoryCtl();
}

// ---- Factory Control + Captcha Sources (Settings tab) --------------------
async function loadFactoryCtl(){
  try{
    var r=await fetch(API+'/factory/control'); if(r.status===401){ location.reload(); return; }
    var d=await r.json(); if(!d.ok) return;
    var rad=document.querySelector('input[name=fc-mode][value="'+(d.mode||'on')+'"]');
    if(rad) rad.checked=true;
    $('fc-delay').value=d.harvest_delay!=null?d.harvest_delay:120;
    $('fc-burst').value=d.burst!=null?d.burst:0;
    $('fc-tor').checked=!!d.harvest_tor;
    var badge=$('fc-mode-badge');
    badge.textContent=d.mode||'on';
    badge.style.color=(d.mode==='on')?'var(--ok)':'var(--bad,#f85149)';
    var f=d.factory||{};
    $('fc-queue').textContent=(f.queue!=null?f.queue:'–')+' / '+(f.queue_target!=null?f.queue_target:'–');
    $('fc-session').textContent=f.session_age_min!=null?f.session_age_min:'–';
    $('fc-mints').textContent=(f.mints||0)+' / '+(f.mint_fails||0);
    $('fc-harvests').textContent=(f.harvests||0)+' / '+(f.harvest_fails||0);
    var note='';
    if(d.harvest_hold_left) note='⚠ harvest retry hold: '+d.harvest_hold_left+'s left';
    if(d.mode==='no_harvest') note=(note?note+' · ':'')+'harvesting STOPPED — serving from existing session/queue';
    if(d.mode==='off') note='factory OFF — all mints fall to other sources';
    $('fc-hold-note').textContent=note;
  }catch(e){}
}
async function saveFactoryCtl(){
  var err=$('fc-err'); err.textContent='';
  var mode=(document.querySelector('input[name=fc-mode]:checked')||{value:'on'}).value;
  try{
    var body={mode:mode,harvest_delay:parseFloat($('fc-delay').value)||120,
              burst:parseInt($('fc-burst').value)||0,harvest_tor:$('fc-tor').checked};
    var r=await fetch(API+'/factory/control',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)});
    var d=await r.json();
    if(!d.ok){ err.textContent=d.error||'save failed'; return; }
    toast('Factory control saved ✓'); loadFactoryCtl();
  }catch(e){ err.textContent='Network error'; }
}
var CS_SOURCES=null;
async function loadCaptchaSources(){
  try{
    var r=await fetch(API+'/captcha/sources'); if(r.status===401){ location.reload(); return; }
    var d=await r.json(); if(!d.ok) return;
    CS_SOURCES=d.sources||[];
    renderCaptchaSources();
  }catch(e){}
}
function renderCaptchaSources(){
  var box=$('cs-list'); if(!box) return;
  $('cs-n').textContent=(CS_SOURCES||[]).length;
  box.innerHTML=(CS_SOURCES||[]).map(function(s){
    var badge=s.live?'<span class="res ok">live</span>':'<span class="res bad">idle</span>';
    var haltBtn=s.halted? '<button class="ghost sm" style="color:var(--ok,#2ea44f);border-color:var(--ok,#2ea44f)" onclick=csHalt(\''+s.name+'\',false)>resume</button>'
                        : '<button class="ghost sm" style="color:var(--bad,#f85149);border-color:var(--bad,#f85149)" onclick=csHalt(\''+s.name+'\',true)>halt</button>';
    return '<div class=pxr><span class=srv>'+(s.pos+1)+'. '+esc(s.name)+' '+badge+'</span>'
      +'<span style="flex:1;display:flex;gap:4px;align-items:center">'
      +'<button class="ghost sm" onclick=csMove(\''+s.name+'\',-1)>↑</button>'
      +'<button class="ghost sm" onclick=csMove(\''+s.name+'\',1)>↓</button>'
      +haltBtn
      +'<label class=row style="gap:4px;align-items:center;margin-left:8px"><span class=hint>slow</span>'
      +'<input type=number min=0 max=60 step=0.5 value="'+(s.slow||0)+'" style="width:60px" onchange=csSlow(\''+s.name+'\',this.value)>s</label>'
      +'</span></div>';
  }).join('');
}
function csMove(name,dir){
  var i=CS_SOURCES.findIndex(function(x){return x.name===name;});
  var j=i+dir;
  if(i<0||j<0||j>=CS_SOURCES.length) return;
  var t=CS_SOURCES[i]; CS_SOURCES[i]=CS_SOURCES[j]; CS_SOURCES[j]=t;
  CS_SOURCES.forEach(function(s,idx){ s.pos=idx; });
  renderCaptchaSources();
}
function csHalt(name,on){
  var s=CS_SOURCES.find(function(x){return x.name===name;});
  if(s) s.halted=!!on;
  renderCaptchaSources();
}
function csSlow(name,val){
  var s=CS_SOURCES.find(function(x){return x.name===name;});
  if(s) s.slow=Math.max(0,Math.min(60,parseFloat(val)||0));
}
async function saveCaptchaSources(){
  var err=$('cs-err'); err.textContent='';
  if(!CS_SOURCES){ return; }
  var body={order:CS_SOURCES.map(function(s){return s.name;}),
            halted:{},slow:{}};
  CS_SOURCES.forEach(function(s){ body.halted[s.name]=!!s.halted; body.slow[s.name]=s.slow||0; });
  try{
    var r=await fetch(API+'/captcha/sources',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)});
    var d=await r.json();
    if(!d.ok){ err.textContent=d.error||'save failed'; return; }
    toast('Captcha sources saved ✓'); loadCaptchaSources();
  }catch(e){ err.textContent='Network error'; }
}

async function killMinters(){
  var btn=event&&event.target; if(btn) btn.disabled=true;
  try{
    var r=await fetch(API+'/minters/kill',{method:'POST'});
    var d=await r.json();
    if(d.ok){ toast('Killed '+d.killed+' minter tab'+(d.killed===1?'':'s')+' — they auto-reconnect fresh ✓'); refresh(); }
    else toast('kill failed: '+(d.error||'?'));
  }catch(e){ toast('kill failed: network error'); }
  if(btn) setTimeout(function(){ btn.disabled=false; }, 1500);
}

async function loadRecentErrors(){
  var box=$('le-list'); if(!box) return;
  try{
    var r=await fetch(API+'/stats');
    var d=await r.json();
    var errs=(d.stats&&d.stats.recent_errors)||[];
    var n=$('le-n'); if(n) n.textContent=errs.length;
    if(!errs.length){ box.innerHTML='<span class=hint>No errors yet — this fills as requests fail.</span>'; return; }
    box.innerHTML = errs.map(function(e){
      return '<div class="pxr" style="cursor:pointer" title="click to append to the retry box" onclick=appendPattern(this)>'+
             '<span class=srv>['+esc(e.ts)+'] '+esc(e.msg)+'</span><span class=res>＋ retry box</span></div>';
    }).join('');
  }catch(e){ box.innerHTML='<span class=hint>failed to load: '+esc(String(e))+'</span>'; }
}

function appendPattern(el){
  var ta=$('rs-patterns'); if(!ta) return;
  var msg=(el.querySelector('.srv')||{}).textContent||'';
  // strip the [hh:mm:ss] prefix — the raw message is the pattern
  var raw=msg.replace(/^\s*\[[^\]]*\]\s*/,'').trim();
  var lines=ta.value.split('\n');
  if(lines.indexOf(raw)!==-1){ toast('already in the retry box'); return; }
  if(ta.value.trim()) ta.value+='/'+String.fromCharCode(10)+raw; else ta.value=raw;
  ta.focus(); toast('appended — hit Save & apply');
}

/* ---- toast + copy ---- */
function toast(m){
  var t=$('toast'); t.textContent=m; t.classList.add('show');
  clearTimeout(window._tt); window._tt=setTimeout(function(){t.classList.remove('show');},1700);
}
function copy(text,label){
  function ok(){ toast((label||'Copied')+' copied ✓'); }
  function fb(){ try{ var ta=document.createElement('textarea'); ta.value=text; ta.style.position='fixed'; ta.style.opacity='0';
    document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta); ok(); }catch(e){ toast('Copy failed'); } }
  if(navigator.clipboard && navigator.clipboard.writeText){ navigator.clipboard.writeText(text).then(ok, fb); } else { fb(); }
}
function copyKey(){ if(AUTH_REQUIRED) toast('Use one of your GLM2API_KEYS values'); else copy('glm','API key'); }
function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];}); }

document.addEventListener('click',function(e){
  var m=e.target.closest && e.target.closest('[data-m]'); if(m){ copy(m.getAttribute('data-m'),'Model'); return; }
  var c=e.target.closest && e.target.closest('[data-copy]'); if(c){ copy(c.getAttribute('data-copy'),'Snippet'); }
});

/* ---- helpers ---- */
function badge(s){ return '<span class="badge b-'+s+'">'+s+'</span>'; }
function ago(t){ if(!t)return '–'; var d=Date.now()/1000-t; if(d<60)return Math.round(d)+'s ago'; if(d<3600)return Math.round(d/60)+'m ago'; if(d<86400)return Math.round(d/3600)+'h ago'; return Math.round(d/86400)+'d ago'; }

/* ---- accounts / status ---- */
var _dragStart=null;

/* Self-pacing screenshot stream: the next frame is requested only AFTER the
   current one has painted (onload) plus a short pacing gap. Requests can never
   pile up regardless of machine load, and frames arrive as fast as the box can
   produce them (~1/s under login load, faster when idle) — the old fixed
   setInterval queued overlapping captures on a slow box and stalled the page. */
var _shotOn=false;
function shotFrame(){
  if(!_shotOn) return;
  $('shot').src=API+'/screenshot?t='+Date.now();
}
function startShotLoop(){
  _shotOn=true;
  $('shot').onload=function(){ setTimeout(shotFrame,450); };
  $('shot').onerror=function(){ setTimeout(shotFrame,1500); };
  shotFrame();
}
function stopShotLoop(){
  _shotOn=false; $('shot').onload=$('shot').onerror=null;
}
function logout(){ fetch(API+'/logout',{method:'POST'}).then(function(){location.reload();}); }
async function refresh(){
 var r=await fetch(API+'/status'); if(r.status===401){ location.reload(); return; }
 var d=await r.json();
 AUTH_REQUIRED=!!d.auth_required;
 $('key-note').innerHTML = AUTH_REQUIRED ? 'required · send <b>Authorization: Bearer &lt;your GLM2API_KEYS&gt;</b>' : 'any value works — e.g. <b>glm</b> (auth not enforced)';
 $('s-active').textContent=d.pool.active; $('s-total').textContent=d.pool.total; $('s-dead').textContent=d.pool.dead;
 if($('acct-n')) $('acct-n').textContent=d.pool.total;
 if($('cap-mode')) $('cap-mode').textContent = d.login_captcha_mode ? ('login captcha: '+d.login_captcha_mode) : '';
 var wk=d.worker||{connected:0,served:0,live:0};
 var wlive=(wk.live===undefined)?wk.connected:wk.live;
 if($('wk-n')) $('wk-n').textContent = wlive ? (wlive+' on') : 'off';
 var mn=d.minter||{connected:0,live:0,mints:0};
 if($('minter-status')) $('minter-status').innerHTML = mn.live
   ? ('🟢 <b style="color:var(--ok)">'+mn.live+' public minter'+(mn.live>1?'s':'')+' live</b> · '+mn.mints+' mints donated')
   : '⚪ no public minters — share the /minter link to recruit some.';
 if($('wk-status')) $('wk-status').innerHTML = wlive
   ? ('🟢 <b style="color:var(--ok)">'+wlive+' worker'+(wlive>1?'s':'')+' connected</b> · '+wk.served+' served — upstream uses <b>your</b> browser IP')
   : (wk.connected
      // socket still open but the tab stopped answering pings — it's frozen /
      // throttled, so we've already stopped routing to it.
      ? ('🟡 <b style="color:var(--warn,#d29922)">'+wk.connected+' worker tab not responding</b> — it\'s backgrounded/frozen, so upstream is using the <b>server</b> IP. Reopen or focus the tab.')
      : '⚪ no worker — upstream uses the <b>server</b> IP. Open a worker tab to use yours.');
 if(d.egress) renderEgress(d.egress);
 var box=$('acct-list'), busy=d.login_state.active;
 box.innerHTML = d.accounts.length ? d.accounts.map(function(a){
   return '<div class=acct><div><div class=em>'+esc(a.email)+(a.note?' <span class=hint>· '+esc(a.note)+'</span>':'')+(a.paused?' <span class="ab ab-dead" style="margin-left:4px">PAUSED</span>':'')+'</div>'+
     '<div class=meta>'+badge(a.status)+' · '+(a.has_token?'token ✓':'no token')+' · last used '+ago(a.last_used)+(a.fail_count?' · '+a.fail_count+' fails':'')+(a.consecutive_errors?' · <span style="color:var(--warn,#d29922)">'+a.consecutive_errors+' errs</span>':'')+(a.total_requests?' · '+a.total_requests+' reqs':'')+(a.last_error?' · <span class=hint title="'+esc(a.last_error)+'">last err</span>':'')+'</div></div>'+
     '<div class=row style="gap:8px">'+
       '<button class="ghost sm" onclick="'+(a.paused?'resumeAcct':'pauseAcct')+'('+a.id+')">'+(a.paused?'Resume':'Pause')+'</button>'+
       (a.status!=='active'&&a.has_token?'<button class="ghost sm" style="color:var(--ok,#2ea44f);border-color:var(--ok,#2ea44f)" onclick="reviveAcct('+a.id+')">Revive</button>':'')+
       '<button class="ghost sm" onclick="doLogin('+a.id+')" '+(busy?'disabled':'')+'>Login</button>'+
       '<button class="danger sm" onclick="del('+a.id+')">Remove</button>'+
     '</div></div>';
 }).join('') : '<div class=hint>No accounts yet — add one below, or paste a token.</div>';
 var ls=d.login_state;
 if(ls.active){
   $('login-card').style.display='block'; $('ls-stage').textContent=ls.stage||'';
   window._manual=!!ls.manual;
   $('manbtn').textContent = ls.manual ? 'Switch to Auto' : 'Switch to Manual';
   $('man-hint').textContent = ls.manual
     ? 'Manual: drag the puzzle piece into the gap on the image, then click Sign in. Use Refresh puzzle for a new one.'
     : 'Auto-solving… click "Switch to Manual" if it struggles.';
   $('shot').style.cursor = ls.manual ? 'crosshair' : 'not-allowed';
   if(!_shotOn) startShotLoop();
 } else {
   if(_shotOn) stopShotLoop();
   window._manual=false; if($('slidebar')) $('slidebar').value=0;
   if(ls.stage==='success'){ $('ls-stage').textContent='success ✓'; } else { $('login-card').style.display='none'; }
 }
}
async function addAcct(){
 var e=$('a-err'); e.textContent='';
 var btn=$('a-btn'); btn.disabled=true; btn.textContent='Adding…';
 try{
   var r=await fetch(API+'/accounts',{method:'POST',headers:{'content-type':'application/json'},
     body:JSON.stringify({email:$('a-email').value,password:$('a-pass').value,note:$('a-note').value})});
   var d=await r.json(); if(!d.ok){ e.textContent=d.error||'Failed'; }
   else { toast('Account added ✓'); $('a-email').value=$('a-pass').value=$('a-note').value=''; refresh(); }
 }catch(x){ e.textContent='Network error'; }
 btn.disabled=false; btn.textContent='Add account';
}
async function addToken(){
 var e=$('a-err'); e.textContent='';
 var r=await fetch(API+'/accounts/token',{method:'POST',headers:{'content-type':'application/json'},
   body:JSON.stringify({blob:$('a-token').value,note:$('a-note').value})});
 var d=await r.json(); if(!d.ok){ e.textContent=d.error||'Failed'; return; }
 toast('Account added ✓'); $('a-token').value=''; refresh();
}
async function doLogin(id){ await fetch(API+'/accounts/'+id+'/login',{method:'POST'}); refresh(); }
async function del(id){ if(!confirm('Remove this account from the pool?'))return; await fetch(API+'/accounts/'+id,{method:'DELETE'}); toast('Account removed'); refresh(); }

/* ---- login session controls ---- */
function doSubmit(){ fetch(API+'/submit',{method:'POST'}); }
function doStop(){ fetch(API+'/login/stop',{method:'POST'}); }
function doRefresh(){ fetch(API+'/login/refresh',{method:'POST'}); }
function toggleManual(){ fetch(API+'/login/manual',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({on:!window._manual})}); }
function shotXY(e){ var sh=$('shot'); var r=sh.getBoundingClientRect();
  return {x:(e.clientX-r.left)*(sh.naturalWidth/sh.clientWidth||1), y:(e.clientY-r.top)*(sh.naturalHeight/sh.clientHeight||1)}; }

/* ---- models ---- */
var ALL_MODELS=[];
var FALLBACK=['glm-5.2','GLM-5.1','GLM-5-Turbo','glm-4.7','0727-360B-API','0727-106B-API'];
// Feature suffixes the proxy accepts on a model id (see the Docs tab). /v1/models
// advertises every valid combination so dropdown-only clients can reach them, but
// listing each as its own card would bury the ~14 real models, so we collapse the
// variants onto their base model and show them as tappable chips.
var SUFFIXES=['nothink','think','high','max','search','nosearch'];
function baseOf(id){
  var parts=String(id).split('-');
  while(parts.length>1 && SUFFIXES.indexOf(parts[parts.length-1].toLowerCase())>=0) parts.pop();
  return parts.join('-');
}
function isFree(id){ return /4\.7|4\.6/i.test(id); }
function family(id){ var m=String(id).toLowerCase().match(/glm-?(\d+)/); if(m) return 'GLM '+m[1]; var p=String(id).split('-')[0]; return p.toUpperCase()||id; }
function modelCard(id, variants){
  var free=isFree(id);
  var ab='<span class="ab '+(free?'ab-free':'ab-acct')+'">'+(free?'🆓 guest':'🔑 account')+'</span>';
  // each variant is its own copyable chip — tapping one copies the FULL suffixed id
  var vs=(variants||[]).map(function(v){
    return '<span class=vchip data-m="'+esc(id+'-'+v)+'" title="Copy '+esc(id+'-'+v)+'">'+esc(v)+'</span>';
  }).join('');
  return '<div class=mwrap><button class=mcard data-m="'+esc(id)+'" title="Copy '+esc(id)+'">'+
           '<span class=mid>'+esc(id)+'</span><div class=abs>'+ab+'</div><span class=cp>📋 tap to copy</span></button>'+
           (vs?'<div class=vrow>'+vs+'</div>':'')+'</div>';
}
function renderModels(){
  var q=(($('m-search').value)||'').toLowerCase().trim();
  // Collapse advertised variants onto their base id. A query matches either the
  // base or any variant, so searching "search" still finds the models that have it.
  var bases=[], vmap={};
  ALL_MODELS.forEach(function(m){
    var b=baseOf(m);
    if(vmap[b]===undefined){ vmap[b]=[]; bases.push(b); }
    if(m!==b) vmap[b].push(m.slice(b.length+1));
  });
  var src=bases;
  if(q) src=bases.filter(function(b){
    if(b.toLowerCase().indexOf(q)>=0) return true;
    return vmap[b].some(function(v){ return (b+'-'+v).toLowerCase().indexOf(q)>=0; });
  });
  $('m-count').textContent=src.length;
  var body=$('m-body');
  if(!src.length){ body.innerHTML='<span class=hint>No models match “'+esc(q)+'”.</span>'; return; }
  var groups={}, order=[];
  src.forEach(function(m){ var f=family(m); if(!groups[f]){ groups[f]=[]; order.push(f); } groups[f].push(m); });
  body.innerHTML=order.map(function(f){
    return '<div class=fam>'+esc(f)+'</div><div class=mgrid>'+groups[f].map(function(b){
      return modelCard(b, vmap[b]);
    }).join('')+'</div>';
  }).join('');
}
// Count DISTINCT models, not advertised ids — /v1/models lists every suffix
// combination, so counting raw ids would report ~40 "models" for ~14 real ones.
function countBases(ids){
  var seen={}, n=0;
  ids.forEach(function(m){ var b=baseOf(m); if(!seen[b]){ seen[b]=1; n++; } });
  return n;
}
function loadModels(){
  fetch('/v1/models').then(function(r){return r.json();}).then(function(d){
    ALL_MODELS=(d.data||[]).map(function(x){return x.id;}).filter(Boolean);
    if(!ALL_MODELS.length) ALL_MODELS=FALLBACK.slice();
    $('s-models').textContent=countBases(ALL_MODELS); renderModels();
  }).catch(function(){ ALL_MODELS=FALLBACK.slice(); $('s-models').textContent=countBases(ALL_MODELS); renderModels(); });
}

/* ---- proxies ---- */
var PX_LOADED=false;
async function loadProxy(){
 try{
   var r=await fetch(API+'/proxy'); if(r.status===401)return; var d=await r.json();
   if(!PX_LOADED){ $('px-text').value=d.raw||''; PX_LOADED=true; }
   $('px-on').checked=!!d.enabled;
   $('px-count').textContent=d.count||0;
   $('px-state').textContent=d.enabled?'ON':'off';
   $('px-state').style.color=d.enabled?'var(--ok)':'var(--mut)';
 }catch(e){}
}
async function saveProxy(){
 var err=$('px-err'); err.textContent='';
 var btn=$('px-save'); btn.disabled=true; btn.textContent='Applying…';
 try{
   var r=await fetch(API+'/proxy',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:$('px-text').value,enabled:$('px-on').checked})});
   var d=await r.json();
   toast('Saved · '+(d.count||0)+' prox'+((d.count===1)?'y':'ies')+(d.enabled?' · pool ON':'')+' ✓');
   $('px-count').textContent=d.count||0; $('px-state').textContent=d.enabled?'ON':'off';
   $('px-state').style.color=d.enabled?'var(--ok)':'var(--mut)';
 }catch(e){ err.textContent='Network error'; }
 btn.disabled=false; btn.textContent='Save & apply';
}
async function testProxy(){
 var err=$('px-err'); err.textContent=''; var box=$('px-results');
 var btn=$('px-test'); btn.disabled=true; btn.textContent='Testing…';
 box.innerHTML='<div class=hint style="margin-top:10px">Probing egress IPs… (up to 20s each)</div>';
 try{
   var r=await fetch(API+'/proxy/test',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:$('px-text').value})});
   var d=await r.json();
   if(!d.ok){ box.innerHTML='<div class=err style="margin-top:10px">'+esc(d.error||'test failed')+'</div>'; }
   else {
     var rs=d.results||[], okc=rs.filter(function(x){return x.ok;}).length;
     box.innerHTML='<div class=hint style="margin:12px 0 2px">'+okc+' / '+rs.length+' working</div>'+rs.map(function(x){
       var right=x.ok? '<span class="res ok">✓ '+esc(x.ip)+' · '+x.ms+'ms</span>' : '<span class="res bad">✗ '+esc((x.error||'failed').slice(0,42))+'</span>';
       return '<div class=pxr><span class=srv>'+esc(x.host)+':'+esc(x.port)+(x.username?' <span style="color:var(--mut)">('+esc(x.username)+')</span>':'')+'</span>'+right+'</div>';
     }).join('');
   }
 }catch(e){ box.innerHTML='<div class=err style="margin-top:10px">Test request failed.</div>'; }
 btn.disabled=false; btn.textContent='Test all';
}

/* ---- relays / egress pool ---- */
var RL_LOADED=false;
var MR_LOADED=false;
async function loadMintRelays(){
  try{
    var r=await fetch(API+'/mintrelays'); if(r.status===401){ location.reload(); return; }
    var d=await r.json(); if(!d.ok) return;
    if(!MR_LOADED){ $('mr-text').value=d.relays||''; $('mr-on').checked=!!d.enabled; MR_LOADED=true; }
    $('mr-n').textContent=d.enabled?'on':'off';
    $('mr-n').style.color=d.enabled?'var(--ok,#2ea44f)':'var(--mut,#8b949e)';
  }catch(e){}
}
async function saveMintRelays(){
  var r=await fetch(API+'/mintrelays',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({relays:$('mr-text').value,enabled:$('mr-on').checked})});
  var d=await r.json(); if(d.ok){ toast('Mint relays saved — live on next request ✓'); loadMintRelays(); }
}
async function testMintRelays(){
  $('mr-err').textContent='minting… (cold relay may take ~60s)';
  var r=await fetch(API+'/mintrelays/test',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({relays:$('mr-text').value})});
  var d=await r.json();
  $('mr-err').textContent='';
  $('mr-err').innerHTML = d.ok ? ('✅ param minted in '+(d.ms/1000).toFixed(1)+'s: <code>'+esc(d.param_head)+'</code>…') : ('❌ '+(d.error||'mint failed'));
}
async function loadRelays(){
 try{
   var r=await fetch(API+'/relays'); if(r.status===401)return; var d=await r.json();
   if(!RL_LOADED){ $('rl-text').value=d.raw||''; RL_LOADED=true; }
   $('rl-on').checked=!!d.enabled;
   $('rl-count').textContent=d.count||0;
   $('rl-state').textContent=d.enabled?'ON':'off';
   $('rl-state').style.color=d.enabled?'var(--ok)':'var(--mut)';
 }catch(e){}
}
async function saveRelays(){
 var err=$('rl-err'); err.textContent='';
 var btn=$('rl-save'); btn.disabled=true; btn.textContent='Applying…';
 try{
   var r=await fetch(API+'/relays',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:$('rl-text').value,enabled:$('rl-on').checked})});
   var d=await r.json();
   toast('Saved · '+(d.count||0)+' relay'+((d.count===1)?'':'s')+(d.enabled?' · pool ON':'')+' ✓');
   $('rl-count').textContent=d.count||0; $('rl-state').textContent=d.enabled?'ON':'off';
   $('rl-state').style.color=d.enabled?'var(--ok)':'var(--mut)';
 }catch(e){ err.textContent='Network error'; }
 btn.disabled=false; btn.textContent='Save & apply';
}
async function testRelays(){
 var err=$('rl-err'); err.textContent=''; var box=$('rl-results');
 var btn=$('rl-test'); btn.disabled=true; btn.textContent='Testing…';
 box.innerHTML='<div class=hint style="margin-top:10px">Probing relay egress IPs… (up to 20s each)</div>';
 try{
   var r=await fetch(API+'/relays/test',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:$('rl-text').value})});
   var d=await r.json();
   if(!d.ok){ box.innerHTML='<div class=err style="margin-top:10px">'+esc(d.error||'test failed')+'</div>'; }
   else {
     var rs=d.results||[], okc=rs.filter(function(x){return x.ok;}).length;
     box.innerHTML='<div class=hint style="margin:12px 0 2px">'+okc+' / '+rs.length+' working</div>'+rs.map(function(x){
       var host=String(x.relay||'').replace(/^https?:\/\//,'').split(/[\/?]/)[0];
       var right=x.ok? '<span class="res ok">✓ '+esc(x.ip)+' · '+x.ms+'ms</span>' : '<span class="res bad">✗ '+esc((x.error||'failed').slice(0,52))+'</span>';
       return '<div class=pxr><span class=srv>'+esc(host)+'</span>'+right+'</div>';
     }).join('');
   }
 }catch(e){ box.innerHTML='<div class=err style="margin-top:10px">Test request failed.</div>'; }
 btn.disabled=false; btn.textContent='Test all';
}
async function clearCooldowns(){
 try{
   await fetch(API+'/relays/cooldowns/clear',{method:'POST'});
   toast('Cooldowns cleared ✓'); refresh();
 }catch(e){ toast('Failed'); }
}
var TR_LOADED=false;
async function loadTor(){
 try{
   var r=await fetch(API+'/tor'); if(r.status===401)return; var d=await r.json();
   if(!TR_LOADED){ $('tr-host').value=d.host||'127.0.0.1'; $('tr-port').value=d.port||9050; $('tr-circuits').value=d.circuits||4; TR_LOADED=true; }
   $('tr-on').checked=!!d.enabled;
   $('tr-n').textContent=d.enabled?'on':'off';
   $('tr-n').style.color=d.enabled?'var(--ok)':'var(--mut)';
 }catch(e){}
}
async function saveTor(){
 var err=$('tr-err'); err.textContent='';
 var btn=$('tr-save'); btn.disabled=true; btn.textContent='Applying…';
 try{
   var r=await fetch(API+'/tor',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({enabled:$('tr-on').checked,host:$('tr-host').value,port:$('tr-port').value,circuits:$('tr-circuits').value})});
   var d=await r.json();
   toast('Tor '+(d.enabled?('ON · '+d.circuits+' circuits'):'off')+' ✓');
   $('tr-n').textContent=d.enabled?'on':'off';
   $('tr-n').style.color=d.enabled?'var(--ok)':'var(--mut)';
 }catch(e){ err.textContent='Network error'; }
 btn.disabled=false; btn.textContent='Save & apply';
}
async function testTor(){
 var err=$('tr-err'); err.textContent=''; var box=$('tr-results');
 var btn=$('tr-test'); btn.disabled=true; btn.textContent='Testing…';
 box.innerHTML='<div class=hint style="margin-top:10px">Building circuits and probing exit IPs… (a cold circuit can take ~30s)</div>';
 try{
   var r=await fetch(API+'/tor/test',{method:'POST'});
   var d=await r.json();
   if(!d.ok){ box.innerHTML='<div class=err style="margin-top:10px">'+esc(d.error||'test failed')+'</div>'; }
   else {
     var rs=d.results||[], okc=rs.filter(function(x){return x.ok;}).length;
     var uniq={}; rs.forEach(function(x){ if(x.ok) uniq[x.ip]=1; });
     box.innerHTML='<div class=hint style="margin:12px 0 2px">'+okc+' / '+rs.length+' circuits up · '+Object.keys(uniq).length+' distinct exit IPs</div>'+rs.map(function(x){
       var right=x.ok? '<span class="res ok">✓ '+esc(x.ip)+' · '+x.ms+'ms</span>' : '<span class="res bad">✗ '+esc((x.error||'failed').slice(0,52))+'</span>';
       return '<div class=pxr><span class=srv>🧅 '+esc(x.circuit)+'</span>'+right+'</div>';
     }).join('');
   }
 }catch(e){ box.innerHTML='<div class=err style="margin-top:10px">Test request failed.</div>'; }
 btn.disabled=false; btn.textContent='Test circuits';
}
var TRL_LOADED=false;
async function loadTorRelays(){
 try{
   var r=await fetch(API+'/torrelays'); if(r.status===401)return; var d=await r.json();
   if(!TRL_LOADED){ $('trl-text').value=d.raw||''; TRL_LOADED=true; }
   $('trl-on').checked=!!d.enabled;
   $('trl-lock').checked=!!d.tor_lock;
   if(d.max_retries!==undefined)$('trl-retries').value=d.max_retries;
   if(d.no_cooldown!==undefined)$('trl-nocd').checked=!!d.no_cooldown;
   $('trl-n').textContent=(d.count||0)+' · '+(d.enabled?'on':'off')+(d.tor_lock?' · LOCKED':'');
   $('trl-n').style.color=d.enabled?'var(--ok)':'var(--mut)';
 }catch(e){}
}
async function saveTorRelays(){
 var err=$('trl-err'); err.textContent='';
 var btn=$('trl-save'); btn.disabled=true; btn.textContent='Applying…';
 try{
   var r=await fetch(API+'/torrelays',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:$('trl-text').value,enabled:$('trl-on').checked,max_retries:parseInt($('trl-retries').value)||0,no_cooldown:$('trl-nocd').checked})});
   var d=await r.json();
   toast('Saved · '+(d.count||0)+' tor relay'+((d.count===1)?'':'s')+(d.enabled?' · pool ON':'')+' ✓');
   $('trl-n').textContent=(d.count||0)+' · '+(d.enabled?'on':'off')+(d.tor_lock?' · LOCKED':'');
   $('trl-n').style.color=d.enabled?'var(--ok)':'var(--mut)';
 }catch(e){ err.textContent='Network error'; }
 btn.disabled=false; btn.textContent='Save & apply';
}
async function toggleTorLock(){
 var on=$('trl-lock').checked;
 try{
   var r=await fetch(API+'/torrelays/lock',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({on:on})});
   var d=await r.json();
   toast(d.tor_lock?'🔒 Tor-lock ON — all traffic goes through tor relays':'Tor-lock off — normal rotation');
   $('trl-n').textContent=($('trl-n').textContent.split(' · ')[0]||'')+' · '+(document.querySelector('#trl-on') && $('trl-on').checked?'on':'off')+(d.tor_lock?' · LOCKED':'');
 }catch(e){ toast('Failed to toggle'); $('trl-lock').checked=!on; }
}
async function testTorRelays(){
 var err=$('trl-err'); err.textContent=''; var box=$('trl-results');
 var btn=$('trl-test'); btn.disabled=true; btn.textContent='Testing…';
 box.innerHTML='<div class=hint style="margin-top:10px">Probing Tor exit IPs — fresh circuit per probe, up to 60s each…</div>';
 try{
   var r=await fetch(API+'/torrelays/test',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({text:$('trl-text').value})});
   var d=await r.json();
   if(!d.ok){ box.innerHTML='<div class=err style="margin-top:10px">'+esc(d.error||'test failed')+'</div>'; }
   else {
     var rs=d.results||[], okc=rs.filter(function(x){return x.ok;}).length;
     box.innerHTML='<div class=hint style="margin:12px 0 2px">'+okc+' / '+rs.length+' working — 3 probes each, fresh circuit every probe</div>'+rs.map(function(x){
       var host=String(x.relay||'').replace(/^https?:\/\//,'').split(/[\/?]/)[0];
       var right=x.ok? '<span class="res ok">✓ '+(x.ips||[]).join(' → ')+' · '+(x.distinct||1)+' distinct · '+x.ms+'ms</span>' : '<span class="res bad">✗ '+esc((x.error||'failed').slice(0,52))+'</span>';
       return '<div class=pxr><span class=srv>🧅 '+esc(host)+'</span>'+right+'</div>';
     }).join('');
   }
 }catch(e){ box.innerHTML='<div class=err style="margin-top:10px">Test request failed.</div>'; }
 btn.disabled=false; btn.textContent='Test all';
}
function cdText(s){
 if(!s) return '';
 var h=Math.floor(s/3600), m=Math.floor((s%3600)/60);
 return 'cooldown '+((h>=1)?(h+'h '+(m||0)+'m'):(m+'m'));
}
async function pauseRelay(url){ await fetch(API+'/relays/pause',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({url:url})}); toast('Relay paused'); loadRelays(); }
async function resumeRelay(url){ await fetch(API+'/relays/resume',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({url:url})}); toast('Relay resumed'); loadRelays(); }
function renderEgress(d){
 var box=$('eg-list'); if(!box) return;
 var cs=d.candidates||[];
 $('eg-n').textContent=cs.length;
 box.innerHTML = cs.length ? cs.map(function(c){
   var icon = c.kind==='worker' ? '🧑‍💻' : (c.tor ? '🧅' : (c.kind==='relay' ? '🔗' : (c.kind==='tor' ? '🧅' : '🖥️')));
   var right = c.cooldown>0
     ? '<span class="res bad">⏳ '+cdText(c.cooldown)+'</span>'
     : '<span class="res ok">✓ ready</span>';
   var cnt=(c.reqs||c.errs)?(' · <b>'+c.reqs+'</b> req'+(c.errs?(' · <b style="color:var(--warn,#d29922)" title="'+esc(c.last_error||'')+'">'+c.errs+' err</b>'):'')):'';
   var meta = cnt + (c.kind==='worker' ? ((c.busy?(' · '+c.busy+' busy'):''))
            : (c.kind==='relay' ? '' : ' · own IP (or proxy pool)'));
   return '<div class=pxr><span class=srv>'+icon+' '+esc(c.label||c.key)+meta+'</span>'+right+'</div>';
 }).join('') : '<div class=hint>No egress candidates.</div>';
}

/* ---- init ---- */
$('base-url').textContent=location.origin+'/v1';
$('models-url').textContent=location.origin+'/v1/models';
$('doc-base').textContent=location.origin+'/v1';
$('doc-curl').setAttribute('data-copy', "curl "+location.origin+"/v1/chat/completions -H 'content-type: application/json' -d '"+'{"model":"glm-4.7","messages":[{"role":"user","content":"hi"}]}'+"'");
$('a-pass').addEventListener('keydown',function(e){ if(e.key==='Enter') addAcct(); });
$('a-token').addEventListener('keydown',function(e){ if(e.key==='Enter') addToken(); });

/* manual login on the live screenshot: a near-zero move = click, otherwise drag */
$('shot').addEventListener('mousedown',function(e){ if(!window._manual)return; _dragStart=shotXY(e); e.preventDefault(); });
$('shot').addEventListener('error',function(){});
window.addEventListener('mouseup',function(e){ if(!_dragStart)return; var s=_dragStart, en=shotXY(e); _dragStart=null;
  var moved=Math.abs(en.x-s.x)+Math.abs(en.y-s.y);
  if(moved<6){ fetch(API+'/click',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({x:en.x,y:en.y})}); }
  else { fetch(API+'/drag',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({x1:s.x,y1:s.y,x2:en.x,y2:en.y})}); } });

/* live manual slider bar → real browser handle */
var _sliding=false,_moveTimer=null,_lastFrac=0;
function sendMove(){ _moveTimer=null; if(!_sliding)return;
  fetch(API+'/slide/move',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({fraction:_lastFrac})}); }
async function endSlide(){ if(!_sliding)return; _sliding=false; $('slidebar').style.cursor='grab';
  if(_moveTimer){ clearTimeout(_moveTimer); _moveTimer=null; }
  await fetch(API+'/slide/move',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({fraction:_lastFrac})});
  await fetch(API+'/slide/end',{method:'POST'}); }
$('slidebar').addEventListener('pointerdown',function(){ _sliding=true; $('slidebar').style.cursor='grabbing'; fetch(API+'/slide/start',{method:'POST'}); });
$('slidebar').addEventListener('input',function(){ _lastFrac=$('slidebar').value/1000; if(!_moveTimer)_moveTimer=setTimeout(sendMove,45); });
$('slidebar').addEventListener('pointerup',endSlide);
$('slidebar').addEventListener('pointercancel',endSlide);
window.addEventListener('pointerup',endSlide);

refresh(); setInterval(refresh,2500); loadModels();
</script>
</body></html>"""


def _dashboard_html() -> str:
    return _DASH_HTML.replace("__CSS__", _CSS)


# --------------------------------------------------------------------------- #
# Browser-worker page (served at /worker on the Space's own origin)
# --------------------------------------------------------------------------- #
_GLM_CLIENT_PATH = pathlib.Path(__file__).resolve().parent.parent / "browser" / "glm-client.js"
_glm_client_cache: str | None = None


def _glm_client_js() -> str | None:
    """Serve browser/glm-client.js (cached). Returns None if it's missing."""
    global _glm_client_cache
    if _glm_client_cache is None:
        try:
            _glm_client_cache = _GLM_CLIENT_PATH.read_text(encoding="utf-8")
        except Exception:
            return None
    return _glm_client_cache


_WORKER_HTML = r"""<!doctype html>
<html lang=en><head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=color-scheme content=dark>
<title>glm2api · browser worker</title>
<style>__CSS__
  .big{font-size:15px}
  .dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:7px;vertical-align:middle}
  .dot.on{background:var(--ok);box-shadow:0 0 0 4px rgba(63,185,80,.18)}
  .dot.off{background:var(--bad)}
  .kbig{font-size:30px;font-weight:800;line-height:1.1}
  #wlog{font-family:ui-monospace,monospace;font-size:12px;color:var(--mut);max-height:200px;overflow:auto;margin-top:8px}
  #wlog div{padding:2px 0;border-bottom:1px solid var(--bd2)}
</style>
</head>
<body>
<div class=wrap style="max-width:640px">

  <div class=bar>
    <div class=logo>◈</div>
    <div>
      <h1><b>glm2api</b> · browser worker</h1>
      <div class=sub>upstream chat.z.ai calls run from THIS browser's IP</div>
    </div>
  </div>

  <div class=warnbox id=keepbox>⚠️ <b>Keep this tab open.</b> While it's open and connected, every request to the proxy's <code>/v1</code> endpoint is fulfilled by <b>this browser</b> — so chat.z.ai sees your residential IP, not the server's. Close it and the proxy falls back to the server IP.</div>
  <div class=warnbox id=w-keep style="margin-top:8px">…</div>

  <div class=card>
    <div class=stats style="grid-template-columns:repeat(4,1fr)">
      <div class=stat><b class=kbig id=w-state>…</b><span>status</span></div>
      <div class=stat><b class=kbig id=w-served>0</b><span>served</span></div>
      <div class=stat><b class=kbig id=w-inflight>0</b><span>in flight</span></div>
      <div class=stat><b class=kbig id=w-failed>0</b><span>failed</span></div>
    </div>
    <p class="big" style="margin:14px 0 0"><span class="dot off" id=w-dot></span><span id=w-msg>connecting…</span></p>
    <p class=hint style="margin:8px 0 0">Your egress IP (what chat.z.ai sees): <b id=w-ip>checking…</b></p>
  </div>

  <div class=card>
    <h2>Activity</h2>
    <div id=wlog><div class=hint>Waiting for requests…</div></div>
  </div>

  <p class=hint style="text-align:center;opacity:.6;margin-top:8px"><a href="/admin">← back to dashboard</a> · this page is gated by your admin session</p>
</div>

<script src="/worker/glm-client.js"></script>
<script>
var $ = function(id){ return document.getElementById(id); };

// -------------------------------------------------------------
// BACKGROUND-THROTTLING PREVENTION
// -------------------------------------------------------------
// Why the previous version didn't work:
//   1. An AudioContext created without a user gesture starts SUSPENDED. An
//      oscillator on a suspended context produces nothing, so the tab never
//      became "audible" and never earned the audio exemption.
//   2. gain 0.001 is below the threshold Chrome uses to decide a tab is actually
//      playing audio — even running, it wouldn't have counted.
//   3. navigator.wakeLock.request('screen') REJECTS while the document is hidden,
//      and only keeps the screen on anyway; it does nothing for tab throttling.
// What does work: a genuinely audible (but inaudible-to-humans) low-frequency
// tone on a RUNNING context. While a tab plays audio Chrome exempts it from
// timer throttling and from being frozen/discarded. That needs one user gesture,
// so we arm on any interaction and show the state.
var audioCtx = null, osc = null, armed = false;

function armKeepAlive(){
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    if (!osc) {
      osc = audioCtx.createOscillator();
      var gain = audioCtx.createGain();
      // 30 Hz: essentially inaudible on phone/laptop speakers, but loud enough
      // (-40 dBFS) that the tab counts as playing audio.
      osc.frequency.value = 30;
      gain.gain.value = 0.01;
      osc.connect(gain); gain.connect(audioCtx.destination);
      osc.start();
    }
    armed = (audioCtx.state === 'running');
  } catch (e) { armed = false; }
  paintKeepAlive();
}

function paintKeepAlive(){
  var el = $('w-keep');
  if (!el) return;
  if (armed) {
    el.innerHTML = '<b style="color:var(--ok)">Background mode armed.</b> This tab keeps serving when you switch away.';
  } else {
    el.innerHTML = '<b style="color:var(--bad)">Tap anywhere to arm background mode</b> — until then this tab may be throttled or frozen when you switch away.';
  }
}

['pointerdown','touchstart','keydown','click'].forEach(function(ev){
  document.addEventListener(ev, function(){ if (!armed) armKeepAlive(); }, { passive: true });
});
// A suspended context can be resumed once we're foreground again.
document.addEventListener('visibilitychange', function(){
  if (document.visibilityState === 'visible' && !armed) armKeepAlive();
  if (document.visibilityState === 'visible' && ws && ws.readyState !== 1) connect();
});
armKeepAlive();  // works without a gesture if this origin already has permission

var served = 0, failed = 0, inflight = 0, ws = null, backoff = 800, logEl = $('wlog'), logged = 0;

// Page protocol version — bump when the job vocabulary changes. Sent in the
// hello frame; the server only routes mint jobs to tabs that advertise >= 2
// (older pages crash on them with "reading 'filter'"). After an upgrade,
// reload this tab once to pick up the new code.
var PROTO = 2;

function setState(on, msg){
  $('w-dot').className = 'dot ' + (on ? 'on' : 'off');
  $('w-state').textContent = on ? 'LIVE' : 'off';
  $('w-state').style.color = on ? 'var(--ok)' : 'var(--bad)';
  $('w-msg').innerHTML = msg;
}
function log(s){
  if(logged === 0) logEl.innerHTML = '';
  var d = document.createElement('div'); d.textContent = s; logEl.insertBefore(d, logEl.firstChild);
  logged++; while(logEl.childNodes.length > 40) logEl.removeChild(logEl.lastChild);
}
function tick(){ $('w-served').textContent = served; $('w-inflight').textContent = inflight;
  var f=$('w-failed'); if(f){ f.textContent = failed; f.style.color = failed ? 'var(--bad)' : ''; } }

function classifyKind(e){
  var code = e && e.code, m = (e && e.message) || '';
  if (window.GLM && e instanceof GLM.GLMBlocked) return 'blocked';
  if (window.GLM && e instanceof GLM.GLMCaptchaRejected) return 'captcha';
  if (code === 401 || /unauthor/i.test(m)) return 'auth';
  if (code === 403 || /user level/i.test(m)) return 'model_access';
  return 'upstream';
}

async function handleJob(id, payload){
  inflight++; tick();
  var t0 = Date.now(), n = 0;
  try {
    if (payload.mint) {
      // mint-only job: the server needs a captcha param for a completion it
      // runs on its own egress (relay/direct). Our real-browser mint is the
      // one Aliyun accepts; the param is not IP-locked.
      var param = await GLM.mintCaptchaSerialized();
      if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'captcha', id: id, param: param }));
      log('✓ captcha mint · ' + ((Date.now()-t0)/1000).toFixed(1) + 's');
      return;
    }
    for await (const data of GLM.streamRaw({
      token: payload.token, model: payload.model, messages: payload.messages,
      enableThinking: payload.enableThinking, reasoningEffort: payload.reasoningEffort,
      params: payload.params, webSearch: payload.webSearch,
      mcpServers: payload.mcpServers || null,
    })) {
      n++;
      if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'chunk', id: id, data: data }));
    }
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'done', id: id }));
    served++;
    log('✓ ' + (payload.model || '?') + ' · ' + n + ' chunks · ' + ((Date.now()-t0)/1000).toFixed(1) + 's');
  } catch (e) {
    var kind = classifyKind(e);
    failed++;
    if (ws && ws.readyState === 1)
      ws.send(JSON.stringify({ type: 'error', id: id, kind: kind, detail: (e && e.message) || String(e), code: e && e.code }));
    log('✗ ' + (payload.mint ? 'captcha' : (payload.model || '?')) + ' · ' + kind + ': ' + ((e && e.message) || e));
  } finally {
    inflight--; tick();
  }
}

function connect(){
  var proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(proto + '://' + location.host + '/worker/ws');
  ws.onopen = function(){
    backoff = 800;
    setState(true, '<b style="color:var(--ok)">Connected.</b> Serving upstream calls from your IP.');
    // Report our public IP (cooldown key) and page protocol version (mint-job
    // gating). Best-effort only.
    fetch('https://api.ipify.org?format=json').then(function(r){ return r.json(); })
      .then(function(j){ if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'hello', ip: j.ip || '', proto: PROTO})); })
      .catch(function(){ if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'hello', proto: PROTO})); });
    if (window._ping) clearInterval(window._ping);
    window._ping = setInterval(function(){ if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'ping'})); }, 25000);
  };
  ws.onmessage = function(ev){
    var msg; try { msg = JSON.parse(ev.data); } catch(e){ return; }
    // Answer the server's heartbeat. This runs from the message event, not a
    // timer, so it keeps working even when a background tab's setInterval is
    // clamped — that reply is what stops the server marking us stale.
    if (msg.type === 'ping'){ if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'pong'})); return; }
    if (msg.type === 'pong'){ return; }
    // NOTE: counted in handleJob on the way OUT (success vs failure), not here on
    // arrival — incrementing on dispatch showed "served" for requests that errored,
    // so the tab claimed credit for answers the user never received.
    if (msg.type === 'job'){ handleJob(msg.id, msg.payload); }
  };
  ws.onclose = function(){
    setState(false, 'Disconnected — reconnecting…');
    if (window._ping) clearInterval(window._ping);
    setTimeout(connect, backoff); backoff = Math.min(backoff * 1.7, 15000);
  };
  ws.onerror = function(){ try { ws.close(); } catch(e){} };
}

// show the egress IP this browser presents to the world
fetch('https://api.ipify.org?format=json').then(function(r){ return r.json(); })
  .then(function(j){ $('w-ip').textContent = j.ip || '?'; })
  .catch(function(){ $('w-ip').textContent = '(could not detect)'; });

if (!window.GLM) { setState(false, 'glm-client.js failed to load'); }
else { connect(); }
</script>
</body></html>"""


def _worker_html() -> str:
    return _WORKER_HTML.replace("__CSS__", _CSS)


_MINTER_HTML = r"""<!doctype html>
<html lang=en><head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name=color-scheme content=dark>
<title>glm2api · captcha minter</title>
<style>__CSS__
  .big{font-size:15px}
  .dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:7px;vertical-align:middle}
  .dot.on{background:var(--ok);box-shadow:0 0 0 4px rgba(63,185,80,.18)}
  .dot.off{background:var(--bad)}
  .kbig{font-size:30px;font-weight:800;line-height:1.1}
  #wlog{font-family:ui-monospace,monospace;font-size:12px;color:var(--mut);max-height:200px;overflow:auto;margin-top:8px}
  #wlog div{padding:2px 0;border-bottom:1px solid var(--bd2)}
</style>
</head>
<body>
<div class=wrap style="max-width:640px">

  <div class=bar>
    <div class=logo>◈</div>
    <div>
      <h1><b>glm2api</b> · captcha minter</h1>
      <div class=sub>donate spare browser cycles — mint captchas for free API access</div>
    </div>
  </div>

  <div class=warnbox>✅ <b>This page is mint-only.</b> Your browser only solves Aliyun captchas locally. No proxy traffic flows through your machine, nothing about you is stored, and no conversation content ever passes through your browser.</div>
  <div class=warnbox id=w-keep style="margin-top:8px">…</div>

  <div class=card>
    <div class=stats style="grid-template-columns:repeat(3,1fr)">
      <div class=stat><b class=kbig id=w-state>…</b><span>status</span></div>
      <div class=stat><b class=kbig id=w-served>0</b><span>mints</span></div>
      <div class=stat><b class=kbig id=w-inflight>0</b><span>in flight</span></div>
    </div>
    <p class="big" style="margin:14px 0 0"><span class="dot off" id=w-dot></span><span id=w-msg>connecting…</span></p>
    <p class=hint style="margin:8px 0 0">Your egress IP (what z.ai sees): <b id=w-ip>checking…</b></p>
  </div>

  <div class=card>
    <h2>Activity</h2>
    <div id=wlog><div class=hint>Waiting for mint jobs…</div></div>
  </div>

  <p class=hint style="text-align:center;opacity:.6;margin-top:8px">public page — no login needed · close the tab any time to stop helping</p>
</div>

<script src="/minter/glm-client.js"></script>
<script>
var $ = function(id){ return document.getElementById(id); };

var audioCtx = null, osc = null, armed = false;
function armKeepAlive(){
  try {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    if (!osc) {
      osc = audioCtx.createOscillator();
      osc.frequency.value = 30;
      var gain = audioCtx.createGain();
      gain.gain.value = 0.01;
      osc.connect(gain); gain.connect(audioCtx.destination);
      osc.start();
    }
    armed = (audioCtx.state === 'running');
  } catch (e) { armed = false; }
  paintKeepAlive();
}
function paintKeepAlive(){
  var el = $('w-keep');
  if (!el) return;
  if (armed) {
    el.innerHTML = '<b style="color:var(--ok)">Background mode armed.</b> This tab keeps minting when you switch away.';
  } else {
    el.innerHTML = '<b style="color:var(--bad)">Tap anywhere to arm background mode</b> — until then this tab may be throttled or frozen when you switch away.';
  }
}
['pointerdown','touchstart','keydown','click'].forEach(function(ev){
  document.addEventListener(ev, function(){ if (!armed) armKeepAlive(); }, { passive: true });
});
document.addEventListener('visibilitychange', function(){
  if (document.visibilityState === 'visible' && !armed) armKeepAlive();
  if (document.visibilityState === 'visible' && ws && ws.readyState !== 1) connect();
});
armKeepAlive();

var served = 0, failed = 0, inflight = 0, ws = null, backoff = 800, logEl = $('wlog'), logged = 0;
var PROTO = 2;

function setState(on, msg){
  $('w-dot').className = 'dot ' + (on ? 'on' : 'off');
  $('w-state').textContent = on ? 'LIVE' : 'off';
  $('w-state').style.color = on ? 'var(--ok)' : 'var(--bad)';
  $('w-msg').innerHTML = msg;
}
function log(s){
  if(logged === 0) logEl.innerHTML = '';
  var d = document.createElement('div'); d.textContent = s; logEl.insertBefore(d, logEl.firstChild);
  logged++; while(logEl.childNodes.length > 40) logEl.removeChild(logEl.lastChild);
}
function tick(){ $('w-served').textContent = served; $('w-inflight').textContent = inflight; }

async function handleJob(id, payload){
  inflight++; tick();
  var t0 = Date.now();
  try {
    // MINT-ONLY page: refuse anything that is not a mint job. Even though the
    // server hub cannot dispatch completions here, the page enforces it too.
    if (!payload || !payload.mint) throw new Error('minter page: non-mint job refused');
    var param = await GLM.mintCaptchaSerialized();
    if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'captcha', id: id, param: param }));
    served++;
    log('✓ captcha mint · ' + ((Date.now()-t0)/1000).toFixed(1) + 's');
  } catch (e) {
    failed++;
    if (ws && ws.readyState === 1)
      ws.send(JSON.stringify({ type: 'error', id: id, kind: 'upstream', detail: (e && e.message) || String(e), code: (e && e.code) || 502 }));
    log('✗ captcha mint · ' + ((e && e.message) || e));
  } finally {
    inflight--; tick();
  }
}

function connect(){
  var proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(proto + '://' + location.host + '/minter/ws');
  ws.onopen = function(){
    backoff = 800;
    setState(true, '<b style="color:var(--ok)">Connected.</b> Minting captchas for the pool. Thanks!');
    fetch('https://api.ipify.org?format=json').then(function(r){ return r.json(); })
      .then(function(j){ if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'hello', ip: j.ip || '', proto: PROTO})); })
      .catch(function(){ if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'hello', proto: PROTO})); });
    if (window._ping) clearInterval(window._ping);
    window._ping = setInterval(function(){ if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'ping'})); }, 25000);
  };
  ws.onmessage = function(ev){
    var msg; try { msg = JSON.parse(ev.data); } catch(e){ return; }
    if (msg.type === 'ping'){ if (ws && ws.readyState === 1) ws.send(JSON.stringify({type:'pong'})); return; }
    if (msg.type === 'pong'){ return; }
    if (msg.type === 'job'){ handleJob(msg.id, msg.payload); }
  };
  ws.onclose = function(){
    setState(false, 'Disconnected — reconnecting…');
    if (window._ping) clearInterval(window._ping);
    setTimeout(connect, backoff); backoff = Math.min(backoff * 1.7, 15000);
  };
  ws.onerror = function(){ try { ws.close(); } catch(e){} };
}

fetch('https://api.ipify.org?format=json').then(function(r){ return r.json(); })
  .then(function(j){ $('w-ip').textContent = j.ip || '?'; })
  .catch(function(){ $('w-ip').textContent = '(could not detect)'; });

if (!window.GLM) { setState(false, 'glm-client.js failed to load'); }
else { connect(); }
</script>
</body></html>"""


def _minter_html() -> str:
    return _MINTER_HTML.replace("__CSS__", _CSS)
