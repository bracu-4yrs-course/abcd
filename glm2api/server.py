"""OpenAI-compatible FastAPI server in front of chat.z.ai (GLM)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from . import admin, auth, devweb
from .accounts import account_manager
from .captcha import get_provider
from .debug import _cut, dbg
from . import events
from .config import settings
from .relays import egress_pool
from .stats import stats, flush_now as stats_flush
from . import stats as stats_persistence
from .translate import OpenAITranslator
from . import worker as worker_mod
from .variants import apply_capabilities, effort_levels, parse_variant, variant_ids, REASONING_LEVELS
from .coding import (CODING_PREFIX, PROMPT_VERSION, ToolParser, apply_injections,
                     build_coding_prompt, build_nudge_call, build_param_map,
                     fold_tool_results, _nudge_level)
from .worker import worker_hub, minter_hub
from .zai_client import (
    CaptchaRejected,
    IPBlocked,
    ModelAccessError,
    TruncatedStream,
    UpstreamError,
    ZaiClient,
    upload_image_file,
)

# Default model when the client sends none / an unknown one.
_DEFAULT_MODEL = "glm-5.4"

# Fallback model list (used if the upstream /api/models call fails). Mirrors the
# live chat.z.ai lineup as of the GLM-5.4 launch (prod-fe-1.2.46 era, 2026-11).
# glm-4.7 and the 5.1/Turbo/360B lineups are retired upstream.
_FALLBACK_MODELS = ["glm-5.4", "x-preview-l", "glm-5.3", "glm-5.2"]

# Capabilities assumed when the live /api/models call fails, so suffixes keep
# working on a fallback. Mirrors what chat.z.ai reports today (2026-11-27,
# prod-fe-1.2.46): glm-5.4 / x-preview-l / glm-5.3 expose low/high/max
# efforts; glm-5.2 keeps its high/max + skip_think behaviour.
_FALLBACK_CAPS: dict[str, dict[str, Any]] = {
    "glm-5.4": {"think": True, "reasoning_effort": True,
                "web_search": True, "mcp": True, "effort_levels": ["low", "high", "max"]},
    "x-preview-l": {"think": True, "reasoning_effort": True,
                    "web_search": True, "mcp": True, "effort_levels": ["low", "high", "max"]},
    "glm-5.3": {"think": True, "reasoning_effort": True, "web_search": True,
                "mcp": True, "effort_levels": ["low", "high", "max"]},
    "glm-5.2": {"think": True, "skip_think": True, "reasoning_effort": True,
                "web_search": True, "mcp": True, "effort_levels": ["high", "max"]},
}

# Legacy / convenience aliases -> current z.ai model ids. The upstream lineup
# changes over time (e.g. glm-4.6 was RETIRED in the 1.1.67 refresh, which made
# every glm-4.6 request 500). Keys are matched case-insensitively; anything not
# resolvable here falls back to _DEFAULT_MODEL so service never silently dies.
_MODEL_ALIASES = {
    # Retired ids -> live lineup (glm-4.7/5.1/Turbo/360B are all gone as of
    # prod-fe-1.2.46). Keep vision models on the vision tier.
    "glm-4.6": "glm-5.4",
    "glm-4.6v": "glm-4.6v",
    "glm-4.7": "glm-5.4",
    "glm-4.5": "glm-5.4",
    "glm-4.5-air": "glm-5.4",
    "glm-4-air": "glm-5.4",
    "glm-4": "glm-5.4",
    "glm-5.1": "glm-5.3",
    "GLM-5.1": "glm-5.3",
    "glm-5-turbo": "glm-5.3",
    "GLM-5-Turbo": "glm-5.3",
    "0727-360B-API": "glm-5.4",
    "0727-106B-API": "glm-5.4",
}


def _resolve_model(requested: str | None, ids: list[str]) -> str:
    """Map a client-requested model onto a currently-valid upstream id.

    Exact match wins; then case-insensitive match; then the alias table; otherwise
    fall back to the default. This keeps fixed client presets (e.g. Lumiverse asking
    for a retired model) working across upstream lineup changes."""
    default = _DEFAULT_MODEL if _DEFAULT_MODEL in ids else (ids[0] if ids else _DEFAULT_MODEL)
    if not requested:
        return default
    if requested in ids:
        return requested
    by_low = {i.lower(): i for i in ids}
    low = requested.lower()
    if low in by_low:
        return by_low[low]
    alias = _MODEL_ALIASES.get(low)
    if alias:
        if alias in ids:
            return alias
        if alias.lower() in by_low:
            return by_low[alias.lower()]
    return default


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.zai = ZaiClient()
    app.state.zai.tokens.pool = account_manager  # DB-backed registered-token pool
    app.state.captcha = get_provider()
    await app.state.captcha.start()
    app.state.models_cache = None
    app.state.model_caps = {}
    app.state.models_cache_ts = 0.0
    stats_persistence.start_persistence()
    try:
        yield
    finally:
        stats_flush()
        await app.state.captcha.aclose()
        await app.state.zai.aclose()
        await account_manager.aclose()


app = FastAPI(title="glm2api", version="0.1.0", lifespan=lifespan)
app.include_router(admin.router)
app.include_router(devweb.router)


# --------------------------------------------------------------------------- #
# Browser-worker WebSocket
# --------------------------------------------------------------------------- #
@app.websocket("/worker/ws")
async def worker_ws(ws: WebSocket) -> None:
    """A browser tab (served at /worker) connects here to become an egress worker.
    Gated by the admin session cookie — only the operator's browser can register."""
    if not auth.valid_session(ws.cookies.get(auth.COOKIE_NAME)):
        await ws.close(code=4401)
        return
    await ws.accept()
    worker = worker_hub.register(ws, agent=ws.headers.get("user-agent", ""))

    async def heartbeat() -> None:
        """Ping the tab so its replies prove it can still run JS.

        The tab pings us too, but a throttled background tab's setInterval can be
        clamped to ~1/min (or frozen outright), so we can't rely on it to speak
        first. A server-driven ping is answered from the WS message event, which
        stays live longer than timers do — and if it stops being answered, the
        worker goes stale and requests fall back to server egress."""
        try:
            while True:
                await asyncio.sleep(worker_mod.PING_INTERVAL)
                await worker.send({"type": "ping"})
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — socket gone
            pass

    hb = asyncio.create_task(heartbeat())
    try:
        while True:
            raw = await ws.receive_text()
            worker.touch()  # any traffic at all proves the tab is executing
            try:
                msg = json.loads(raw)
            except (ValueError, TypeError):
                continue
            kind = msg.get("type")
            if kind == "ping":
                await worker.send({"type": "pong"})
                continue
            if kind == "pong":
                continue  # touch() above already recorded the proof of life
            if kind == "hello":
                # The tab announces its public egress IP — cooldowns key on the
                # IP, so every tab behind the same connection shares a block —
                # and its page protocol version, so mint jobs only ever go to
                # tabs whose JS understands them.
                worker.ip = str(msg.get("ip") or "")[:64]
                try:
                    worker.proto = int(msg.get("proto") or 0)
                except (TypeError, ValueError):
                    worker.proto = 0
                continue
            worker.on_frame(msg)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 — never let a worker socket crash the app
        pass
    finally:
        hb.cancel()
        worker_hub.unregister(worker)


@app.websocket("/minter/ws")
async def minter_ws(ws: WebSocket) -> None:
    """PUBLIC captcha-minter socket (no auth — this is the point).

    Minters are mint-ONLY: MinterHub has no completion dispatch, so an account
    token or a conversation can never be routed to a stranger's tab. The tab
    mints via Aliyun's SDK from its own browser profile; the payload it
    receives is {"mint": true} and nothing else. Private (authed) worker
    tabs are tried first; public minters are the second tier."""
    await ws.accept()
    worker = minter_hub.register(ws, agent=ws.headers.get("user-agent", ""))
    if worker is None:
        await ws.close(code=4403)  # minter cap reached
        return

    async def heartbeat() -> None:
        try:
            while True:
                await asyncio.sleep(worker_mod.PING_INTERVAL)
                await worker.send({"type": "ping"})
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — socket gone
            pass

    hb = asyncio.create_task(heartbeat())
    try:
        while True:
            raw = await ws.receive_text()
            worker.touch()
            try:
                msg = json.loads(raw)
            except (ValueError, TypeError):
                continue
            kind = msg.get("type")
            if kind == "ping":
                await worker.send({"type": "pong"})
                continue
            if kind == "pong":
                continue
            if kind == "hello":
                worker.ip = str(msg.get("ip") or "")[:64]
                try:
                    worker.proto = int(msg.get("proto") or 0)
                except (TypeError, ValueError):
                    worker.proto = 0
                continue
            worker.on_frame(msg)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001 — never let a minter socket crash the app
        pass
    finally:
        hb.cancel()
        minter_hub.unregister(worker)


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
def _check_auth(authorization: str | None) -> None:
    if not settings.api_keys:
        return
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if token not in settings.api_keys:
        raise HTTPException(status_code=401, detail="Invalid API key")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _openai_params(body: dict[str, Any]) -> dict[str, Any]:
    """Map OpenAI sampling fields onto z.ai params."""
    params: dict[str, Any] = {}
    for src in ("temperature", "top_p", "max_tokens", "top_k", "frequency_penalty",
                "presence_penalty"):
        if body.get(src) is not None:
            params[src] = body[src]
    stop = body.get("stop")
    if stop:
        params["stop"] = stop if isinstance(stop, list) else [stop]
    return params


def _sse(obj: dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _error_chunk(model: str, cid: str, created: int, message: str, kind: str) -> dict[str, Any]:
    try:  # async error accounting — kind is the error type key
        stats.request_error(kind)
        stats.recent_error(f"{kind}: {message}")
    except Exception:
        pass
    return {
        "id": cid,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": {"content": f"\n\n[glm2api error: {message}]"},
                     "finish_reason": "stop"}],
        "error": {"message": message, "type": kind},
    }


# --------------------------------------------------------------------------- #
# Upstream-error classification (drives account rotation)
# --------------------------------------------------------------------------- #
# An upstream error rotates to the NEXT account and retries ONLY if it is one of
# these known per-account / transient failures. Everything NOT matched here is
# surfaced to the caller immediately — most importantly an IP-flag / risk-control
# error, which every account shares (same outbound proxy), so rotating can't fix
# it; the user needs that error back to switch proxies. Allowlist, not denylist:
# when in doubt we bubble, never silently burn the whole pool.
_ROTATE_CODES = {429, 500, 502, 503, 504}
# Markers matched against the error DETAIL (case-insensitive).
#   "capacity"        -> "Model is currently at capacity. Please try again later…"
#   "something went wrong" / INTERNAL_ERROR -> z.ai's generic transient failure. It
#     fires intermittently on a perfectly valid request (measured: the SAME prompt
#     failed then succeeded seconds later, across every reasoning level), so it must
#     be retried. Treating it as fatal was why a request would sometimes return
#     nothing at all while an identical retry worked.
_ROTATE_MARKERS = ("capacity", "something went wrong", "try again later")
_ROTATE_CODE_NAMES = {"INTERNAL_ERROR"}
# Quota / rate-limit exhaustion. Free-tier accounts burn a per-account quota,
# so the fix is rotating to the next account; only when EVERY account is dry
# does the error surface — shaped as an OpenAI-style 429 (type rate_limited)
# so well-behaved clients back off instead of hammering.
_QUOTA_MARKERS = ("quota", "rate limit", "too many requests", "too frequent",
                  "exceeded", "insufficient", "limit reached")
# z.ai bans the ACCOUNT (not the IP): USER_BLOCKED with an unblock timestamp
# ~year 2125+ means a permanent ban. The account must leave the pool at once —
# rotating through it just burns captcha mints on a guaranteed failure.
_BLOCKED_MARKERS = ("user_blocked", "user is blocked", "account blocked")


def _is_user_blocked(e: Exception | None) -> bool:
    if e is None:
        return False
    detail = str(getattr(e, "detail", e)).lower()
    return any(m in detail for m in _BLOCKED_MARKERS)


def _blocked_user_id(e: Exception | None) -> str | None:
    """Pull the user_id out of a USER_BLOCKED payload, if present."""
    import re as _re
    m = _re.search(r"['\"]user_id['\"]\s*:\s*['\"]([^'\"]+)", str(getattr(e, "detail", e)))
    return m.group(1) if m else None


def _is_quota_error(e: Exception | None) -> bool:
    """Does this error look like per-account quota/rate-limit exhaustion?
    Used to shape the FINAL all-accounts-failed error as rate_limited."""
    if e is None:
        return False
    detail = str(getattr(e, "detail", e)).lower()
    try:
        code_num = int(getattr(e, "code", None))
    except (TypeError, ValueError):
        code_num = None
    if code_num == 429:
        return True
    # "exceeded" also matches context-length errors — those are request-bound,
    # not account-bound, and rotating never fixes them.
    if "context" in detail or "maximum length" in detail:
        return False
    return any(m in detail for m in _QUOTA_MARKERS)


async def _token_still_valid(zai: ZaiClient, token: str) -> bool:
    """Cheap liveness probe: can this token still list models?

    A 401 on a completion is no longer proof the account is dead (1h token
    expiry + WAF weirdness since 2026-11). This GET on /api/models is the same
    gate z.ai's own FE uses to decide re-login, so it matches reality."""
    from .zai_client import aux_get
    try:
        r = await aux_get(
            "/api/models",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": settings.user_agent,
                "X-Region": settings.region,
            },
            get_client=zai._get_client,
        )
        return r.status_code == 200
    except Exception:
        return False


def _classify_upstream_error(e: UpstreamError) -> str:
    """Return how to handle an upstream error:
      'dead'   — token expired/invalid (401): retire it AND rotate on.
      'blocked'— z.ai banned the ACCOUNT (USER_BLOCKED): pause it in the DB
                 (dead status, out of rotation until manually revived) and rotate.
      'rotate' — transient/at-capacity/5xx: rotate to the next account, retry.
      'bubble' — anything else (IP-flag, unknown 4xx, …): surface immediately.
    """
    try:
        code_num: int | None = int(e.code)  # codes can arrive as str
    except (TypeError, ValueError):
        code_num = None
    detail = str(e.detail).lower()
    if _is_user_blocked(e):
        return "blocked"
    if code_num == 401 or "unauthorized" in detail:
        return "dead"
    if code_num in _ROTATE_CODES:
        return "rotate"
    if isinstance(e.code, str) and e.code.upper() in _ROTATE_CODE_NAMES:
        return "rotate"
    if any(m in detail for m in _QUOTA_MARKERS):
        return "rotate"  # account-bound quota — the next account has its own
    if any(m in detail for m in _ROTATE_MARKERS):
        return "rotate"
    return "bubble"


# --------------------------------------------------------------------------- #
# Core completion driver (shared by stream + non-stream)
# --------------------------------------------------------------------------- #
# Captcha source control panel (dashboard → Settings → Captcha Sources).
# Sources: worker-tab, public-minter, factory, mint-relay, server. The operator
# controls WHICH order they're tried, which are HALTED, and a per-source SLOW
# factor (seconds to sleep before using that source — a gentle "deprioritize
# without killing it"). Persisted as one db setting (JSON) + in-memory cache;
# read per mint so changes apply instantly.
_CAPTCHA_SOURCES = ("worker-tab", "public-minter", "factory", "mint-relay", "server")
_src_ctl_cache: dict = {"ts": 0.0, "cfg": None}
# per-mint peer gates the DispatchProvider reads (set by _acquire_captcha)
_pool_peer_gate_state: dict[str, bool] = {}


def _captcha_source_cfg() -> dict:
    """{order: [...], halted: {...}, slow: {...}} with sane defaults."""
    import time as _time
    now = _time.monotonic()
    if _src_ctl_cache["cfg"] is not None and now - _src_ctl_cache["ts"] < 2.0:
        return _src_ctl_cache["cfg"]
    cfg = {"order": list(_CAPTCHA_SOURCES), "halted": {}, "slow": {}}
    try:
        from .db import get_setting
        import json as _json
        raw = get_setting("captcha_sources", "") or ""
        if raw:
            saved = _json.loads(raw)
            order = [s for s in (saved.get("order") or []) if s in _CAPTCHA_SOURCES]
            for s in _CAPTCHA_SOURCES:      # any not mentioned keep default order
                if s not in order:
                    order.append(s)
            cfg["order"] = order
            cfg["halted"] = {k: bool(v) for k, v in (saved.get("halted") or {}).items()
                             if k in _CAPTCHA_SOURCES}
            cfg["slow"] = {}
            for k, v in (saved.get("slow") or {}).items():
                if k in _CAPTCHA_SOURCES:
                    try:
                        cfg["slow"][k] = max(0.0, min(60.0, float(v)))
                    except (TypeError, ValueError):
                        pass
    except Exception:
        pass
    _src_ctl_cache["cfg"] = cfg
    _src_ctl_cache["ts"] = now
    return cfg


def _captcha_source_state() -> list[dict]:
    """Panel data: every source, its position, halt state, slow factor and live
    availability/usage counters."""
    cfg = _captcha_source_cfg()
    from .worker import worker_hub, minter_hub
    out = []
    for i, name in enumerate(cfg["order"]):
        live = False
        try:
            if name == "worker-tab":
                live = worker_hub.has_minter()
            elif name == "public-minter":
                live = minter_hub.has_minter()
            elif name in ("factory", "mint-relay", "server"):
                live = True   # pool members — always candidates
        except Exception:
            pass
        out.append({"name": name, "pos": i,
                    "halted": bool(cfg["halted"].get(name)),
                    "slow": cfg["slow"].get(name, 0.0),
                    "live": live})
    return out


def _captcha_source_update(b: dict) -> None:
    """Apply a panel update: {order, halted, slow} — persisted to db."""
    import json as _json
    from .db import set_setting
    cfg = _captcha_source_cfg()
    if isinstance(b.get("order"), list):
        order = [s for s in b["order"] if s in _CAPTCHA_SOURCES]
        for s in cfg["order"]:           # keep any unmentioned at the tail
            if s not in order:
                order.append(s)
        cfg["order"] = order
    if isinstance(b.get("halted"), dict):
        cfg["halted"] = {k: bool(v) for k, v in b["halted"].items()
                         if k in _CAPTCHA_SOURCES}
    if isinstance(b.get("slow"), dict):
        # REPLACE, not merge — passing {} clears all slow factors (the
        # panel's reset case). halted above is already a wholesale replace.
        cfg["slow"] = {}
        for k, v in b["slow"].items():
            if k in _CAPTCHA_SOURCES:
                try:
                    cfg["slow"][k] = max(0.0, min(60.0, float(v)))
                except (TypeError, ValueError):
                    pass
    set_setting("captcha_sources", _json.dumps(cfg, ensure_ascii=False))
    _src_ctl_cache["cfg"] = cfg
    _src_ctl_cache["ts"] = 0.0


def _set_pool_peer_gates(gates: dict[str, bool]) -> None:
    """Hand the operator's halted-factory/mint-relay flags to the pooled
    dispatcher (module-level, per-mint): the peers list excludes them."""
    _pool_peer_gate_state.update(gates)


async def _acquire_captcha(captcha, force_fresh: bool = False) -> str:
    """Mint one captcha param for a server-side completion.

    Source order / halts / slow-factors come from the dashboard's Captcha
    Sources panel (_captcha_source_cfg). Defaults preserve the original
    behaviour: worker-tab → public-minter → server pool.

    The three pool members (factory, mint-relay, server) are ONE pool call,
    not three: the DispatchProvider rotates them as internal peers, so we
    stop at the FIRST pool entry in the operator's order and let the pool
    decide internally (a halted pool member is excluded inside the peers
    list via _pool_peer_gates, not by re-calling the whole pool). The param
    is valid for any egress — the captcha scene is not IP-locked."""
    cfg = _captcha_source_cfg()

    async def _try_tab(name: str) -> str | None:
        if cfg["halted"].get(name):
            return None
        slow = cfg["slow"].get(name, 0.0)
        if slow > 0:
            await asyncio.sleep(slow)   # operator "slow down": delay before use
        if name == "worker-tab":
            if not worker_hub.has_minter():
                return None
            try:
                v = await worker_hub.mint_captcha()
                events.emit("captcha_source", source="worker-tab")
                return v
            except Exception:  # noqa: BLE001 — fall through to the next source
                events.emit("captcha_source", source="worker-tab (failed) -> next")
                return None
        if name == "public-minter":
            if not minter_hub.has_minter():
                return None
            try:
                v = await minter_hub.mint_captcha()
                events.emit("captcha_source", source="public-minter")
                return v
            except Exception:  # noqa: BLE001 — fall through to the next source
                events.emit("captcha_source", source="public-minter (failed) -> next")
                return None
        return None

    def _pool_gates() -> dict[str, bool]:
        """Halt/slow flags the DispatchProvider should respect per pool peer.
        slow is folded in as a pre-use delay only for the pool entry the
        operator placed FIRST among pool members."""
        return {"factory": bool(cfg["halted"].get("factory")),
                "mint-relay": bool(cfg["halted"].get("mint-relay"))}

    # the first non-halted pool member in operator order is THE pool entry;
    # slow on ANY non-halted pool member delays the call (the three members
    # are one pool call, so per-member slow collapses to the max)
    pool_names = [n for n in ("factory", "mint-relay", "server")]
    first_pool = next((n for n in cfg["order"]
                       if n in pool_names and not cfg["halted"].get(n)), None)
    pool_slow = max((cfg["slow"].get(n, 0.0)
                     for n in pool_names if not cfg["halted"].get(n)),
                    default=0.0)

    for name in cfg["order"]:
        if name in pool_names:
            if name != first_pool:
                continue          # other pool entries: the same single pool call
            if pool_slow > 0:
                await asyncio.sleep(pool_slow)
            gates = _pool_gates()
            if any(gates.values()):
                _set_pool_peer_gates(gates)  # dispatcher excludes halted peers
            try:
                if force_fresh and hasattr(captcha, "mint"):
                    v = await captcha.mint(force_fresh=True)
                    src = "server (fresh mint)"
                else:
                    v = await captcha.mint()
                    src = "server"
                if v:
                    events.emit("captcha_source", source=src)
                    return v
            except Exception:  # noqa: BLE001
                pass
            continue
        v = await _try_tab(name)
        if v:
            return v
    # nothing served — last resort: the pool with NO source gating at all
    # (better a slow mint than a guaranteed captcha-failed error)
    events.emit("captcha_source", source="server (all sources gated -> raw)")
    return await captcha.mint()

def _matches_retry_pattern(error_msg: str) -> bool:
    from .db import get_setting
    patterns = (get_setting("retry_patterns", "") or "").strip()
    if not patterns:
        return False
    msg_lower = error_msg.lower()
    for line in patterns.splitlines():
        pat = line.strip().lower()
        if pat and pat in msg_lower:
            return True
    return False


async def _retry_delay() -> None:
    from .db import get_setting
    import asyncio as _aio
    ms = int(get_setting("retry_delay_ms", "500") or "500")
    if ms > 0:
        await _aio.sleep(ms / 1000.0)


_DATA_URI_RE = None  # compiled lazily to keep import time clean


async def _bridge_images(app: FastAPI, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """OpenAI clients send images as {type: image_url, image_url: {url: data:...}}
    parts. z.ai's v2 endpoint does NOT accept data-URIs — its frontend uploads
    the bytes to POST /api/v1/files/ first and references the returned id
    (cracked from the prod-fe-1.1.92 bundle, verified live: data-URI requests
    hang, guest uploads 401). This bridge rewrites every data-URI image part
    into an uploaded file id using a registered pool token. Passes https URLs
    and non-image parts through untouched."""
    import base64 as _b64
    import re as _re
    import uuid as _uuid

    global _DATA_URI_RE
    if _DATA_URI_RE is None:
        _DATA_URI_RE = _re.compile(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$",
                                   _re.S)

    # Quick scan: any data-URI image part at all?
    found = False
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            for p in c:
                if (isinstance(p, dict) and p.get("type") == "image_url"
                        and str((p.get("image_url") or {}).get("url") or "")
                        .startswith("data:image")):
                    found = True
                    break
        if found:
            break
    if not found:
        return messages

    zai: ZaiClient = app.state.zai
    if not zai.tokens.has_registered:
        # guest tier cannot upload (401) — surface a clean error instead of a hang
        raise HTTPException(
            status_code=400,
            detail="image inputs require a registered account (guest tier "
                   "cannot upload files upstream); add an account in the "
                   "dashboard and retry")

    out: list[dict[str, Any]] = []
    for m in messages:
        c = m.get("content")
        if not isinstance(c, list):
            out.append(m)
            continue
        new_parts: list[Any] = []
        changed = False
        for p in c:
            if not (isinstance(p, dict) and p.get("type") == "image_url"):
                new_parts.append(p)
                continue
            url = str((p.get("image_url") or {}).get("url") or "")
            mo = _DATA_URI_RE.match(url)
            if not mo:
                new_parts.append(p)  # https URL or other — pass through
                continue
            mime, b64 = mo.group(1), mo.group(2)
            try:
                raw = _b64.b64decode(b64)
            except Exception as e:
                raise HTTPException(status_code=400,
                                    detail=f"invalid base64 image: {e}") from e
            ext = mime.split("/", 1)[-1].split("+", 1)[0] or "png"
            fname = _uuid.uuid4().hex[:12] + "." + ext
            meta = await upload_image_file(
                await zai.tokens.get(), raw, fname, zai._get_client)
            fid = meta.get("id") or (meta.get("file") or {}).get("id")
            if not fid:
                raise HTTPException(
                    status_code=502,
                    detail=f"upstream upload returned no file id: "
                           f"{str(meta)[:200]}")
            new_parts.append({"type": "image_url", "image_url": {"url": fid}})
            changed = True
        if changed:
            out.append({**m, "content": new_parts})
        else:
            out.append(m)
    events.emit("images_bridged", count=sum(
        1 for m in out for p in (m.get("content") or [])
        if isinstance(p, dict) and p.get("type") == "image_url"
        and not str((p.get("image_url") or {}).get("url") or "")
        .startswith(("data:", "http"))))
    return out



async def _attempt_streams(
    app: FastAPI, *, model: str, messages: list, enable_thinking: bool,
    reasoning_effort: str | None, params: dict[str, Any], translator: OpenAITranslator,
    web_search: bool = False,
    mcp_servers: list[str] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Run the upstream request, yielding OpenAI chunk dicts.

    Three nested retry loops:
      * account rotation (outer) — on a transient/at-capacity/401 upstream error
        we rotate to the next account in the pool and re-fire the SAME request.
        Budget is one full lap over the active pool PLUS one re-try of the account
        we started on (N+1); the first account that yields real content wins. This
        is safe because the upstream only raises before any content has streamed,
        so a rotated retry never duplicates output. An unknown error bubbles out
        at once instead (rotating accounts can't fix it).
      * captcha retry (middle) — a CAPTCHA rejection re-mints the captcha against
        the SAME account before giving up on it.
      * egress rotation (inner) — every completion runs through one candidate of
        the egress pool (browser-worker tabs, relays, direct), round-robined
        equally so no single IP hammers chat.z.ai. An HTML block page (z.ai's
        per-IP frequency limit) cools that egress down for 24h and moves to the
        next one within the same account/captcha attempt.
    """
    # Dev-web linkage: every event emitted while serving THIS completion is
    # stamped with the translator's response id (short form) — the /dev feed
    # can then group every action (egress pick, captcha source, errors, done)
    # that served one request.
    try:
        events.current_request.set(str(getattr(translator, "id", ""))[:12])
    except Exception:
        pass
    zai: ZaiClient = app.state.zai
    captcha = app.state.captcha
    has_reg = zai.tokens.has_registered

    # N+1: full lap over the active pool, then one more shot at the starter.
    # Guest mode reports 0 active → 1 try (no ring to walk).
    n_active = zai.tokens.active_count()
    account_tries = n_active + 1

    last_err: Exception | None = None

    for acct_attempt in range(account_tries):
        if acct_attempt > 0 and last_err is not None and _matches_retry_pattern(str(last_err)):
            try: zai.tokens.report_error(token, str(last_err))
            except Exception: pass
            await _retry_delay()
            events.emit("account_rotate", attempt=acct_attempt, reason="error pattern match")
            dbg("retry", account=acct_attempt, delta="pattern match -> next account")
        # Rotate once per account attempt: the pool hands out its least-recently
        # used active token (walking 5→6→…→N→1→…), so consecutive attempts march
        # around the ring. Reuse this token across the inner captcha retries.
        token = await zai.tokens.get(
            force_refresh=(acct_attempt > 0 and not has_reg))

        for cap_attempt in range(settings.captcha_retries + 1):
            # ONE captcha per EGRESS ATTEMPT — never reused across retries.
            # Aliyun scores the captcha together with the attempt context
            # (IP + timing), so a param that rode a failed/rejected attempt is
            # worthless on the next IP; replaying it just burns the request.
            # Worker tabs mint their own in-page; every server-side source
            # below (queue pop, direct mint, pooled peers) hands out a
            # distinct fresh param per attempt.
            mint_failed = False  # one failed mint dooms server-side candidates this round
            rotate_account = False  # set when the egress break must ALSO end the captcha round
            # Tor-relay retries: a z.ai block page through a tor relay means
            # that EXIT got flagged — the next request rides a fresh circuit
            # with a new exit, so re-queue the same relay instead of skipping
            # it. Retries are capped by the dashboard's tor_max_retries.
            try:
                _tor_max_r = egress_pool.tor_settings()["max_retries"]
            except Exception:
                _tor_max_r = 2
            _tor_requeued: dict[str, int] = {}
            lap = list(egress_pool.lap())  # mutable: tor retries append to it
            for egress_i, egress in enumerate(lap):
                events.emit("egress_pick", egress=egress.key, egress_kind=egress.kind, model=model)
                # Egress selection: each candidate — a browser-worker tab (call
                # leaves from the OPERATOR's IP), a relay worker (CF / Vercel /
                # Railway egress IP), or the server itself — produces raw upstream
                # `data` objects and raises the SAME error types, so the
                # rotation/retry handling below is identical either way.
                if egress.kind == "worker":
                    source = worker_hub.dispatch_to(
                        egress.worker,
                        token=token, model=model, messages=messages,
                        enable_thinking=enable_thinking, reasoning_effort=reasoning_effort,
                        params=params, web_search=web_search, mcp_servers=mcp_servers,
                    )
                else:
                    # Fresh captcha for THIS egress attempt — new param + this
                    # attempt's IP, every retry. A replayed captcha is dead on
                    # arrival (Aliyun binds it to the failed context).
                    captcha_param: str | None = None
                    if not mint_failed:
                        try:
                            captcha_param = await _acquire_captcha(captcha, force_fresh=(cap_attempt > 0))
                            if cap_attempt > 0 and not has_reg:
                                token = await zai.tokens.get(force_refresh=True)  # fresh guest per captcha retry
                        except Exception as e:  # noqa: BLE001 — Aliyun rejects synthetic mints (F001)
                            mint_failed = True
                            last_err = e
                    if captcha_param is None:
                        # No captcha and can't mint one — every server-side
                        # candidate (relays AND direct) is dead for this round.
                        # Worker tabs mint their own in-page, so skip ahead to
                        # any tab still in the lap; only if none remain is this
                        # actually fatal.
                        if any(c.kind == "worker" for c in lap[egress_i + 1:]):
                            continue
                        yield _error_chunk(translator.model, translator.id, translator.created,
                                           f"captcha mint failed (Aliyun rejects synthetic mints; "
                                           f"open a worker tab or set a residential proxy): {last_err}",
                                           "captcha_failed")
                        return
                    source = zai.stream_completion(
                        token=token, model=model, messages=messages,
                        enable_thinking=enable_thinking, reasoning_effort=reasoning_effort,
                        params=params, captcha_param=captcha_param, web_search=web_search,
                        mcp_servers=mcp_servers,
                        relay=egress.url or None if egress.kind == "relay" else None,
                        proxy=egress.url if egress.kind == "tor" else None,
                    )
                try:
                    async for data in source:
                        dbg("upstream", phase=data.get("phase"),
                            delta=_cut(data.get("delta_content") or ""),
                            keys=sorted(k for k in data if k not in ("delta_content",)))
                        for chunk in translator.feed(data):
                            yield chunk
                    for chunk in translator._finish_chunks():
                        yield chunk
                    events.emit("request_done", model=model, egress=egress.key)
                    stats.egress_result(egress.key, True)
                    try: zai.tokens.report_success(token)
                    except Exception: pass
                    return  # success
                except IPBlocked as e:
                    # This egress IP hit z.ai's frequency limit (HTML block
                    # page). Cool it down for a day and try the next candidate
                    # with the same token — the block page always arrives
                    # instead of the SSE stream, so nothing was emitted yet.
                    last_err = e
                    stats.recent_error(f"ip_blocked: {e}")
                    events.emit("egress_blocked", egress=egress.key, detail=str(e)[:140])
                    stats.egress_result(egress.key, False, str(e)[:140])
                    egress_pool.cooldown(egress.key)
                    # Aliyun scores captcha+request context together — the next
                    # egress attempt mints its own FRESH captcha automatically
                    # (per-attempt minting), so nothing to reset here.
                    if egress.key.startswith("tor-relay:"):
                        # The blocked thing was one Tor EXIT, not the relay —
                        # a re-queue gets a fresh circuit/new exit IP. The
                        # for-loop picks up appended entries, so the retry
                        # happens after the other candidates get their turn.
                        n = _tor_requeued.get(egress.key, 0)
                        if n < _tor_max_r:
                            _tor_requeued[egress.key] = n + 1
                            lap.append(egress)
                            dbg("egress", relay=egress.key,
                                delta="tor exit blocked -> re-queue (fresh circuit)")
                    continue
                except CaptchaRejected as e:
                    last_err = e
                    break  # same account, re-mint captcha (next cap_attempt)
                except TruncatedStream as e:
                    # Upstream died partway. If NOTHING was emitted yet we can safely
                    # rotate and retry; if the caller already has text, retrying would
                    # duplicate it, so close out honestly with finish_reason "length"
                    # instead of pretending the reply finished normally.
                    last_err = e
                    if not translator.started:
                        rotate_account = True
                        break  # rotate to the next account
                    for chunk in translator.truncated_chunks(str(e.detail)):
                        yield chunk
                    return
                except ModelAccessError as e:
                    # tier too low — every account is the same tier, so rotating is
                    # futile; surface it.
                    yield _error_chunk(translator.model, translator.id, translator.created,
                                       f"model not available for this token tier: {e.detail}",
                                       "model_access")
                    return
                except (httpx.TransportError, UpstreamError) as e:
                    # Mid-stream transport loss: retrying would DUPLICATE output
                    # already delivered — close out honestly, never re-queue.
                    if isinstance(e, httpx.TransportError) and translator.started:
                        last_err = e
                        events.emit("egress_down", egress=egress.key, detail=(str(e) or type(e).__name__)[:140])
                        stats.egress_result(egress.key, False, (str(e) or type(e).__name__)[:140])
                        for chunk in translator.truncated_chunks(f"connection lost: {e}"):
                            yield chunk
                        return
                    # RELAY-LEVEL failures (unreachable relay, payment page,
                    # dead deployment, bad PROXY_KEY, z.ai transient errors) on
                    # a tor relay: every request rides a fresh circuit/exit, so
                    # re-queue and retry instead of benching the relay —
                    # "retry on any error" per the tor-retry setting.
                    _tor_key = egress.key if egress.key.startswith("tor-relay:") else None
                    if _tor_key:
                        last_err = e
                        events.emit("egress_retry", egress=egress.key,
                                    detail=(str(e) or type(e).__name__)[:140])
                        n = _tor_requeued.get(_tor_key, 0)
                        if n < _tor_max_r:
                            _tor_requeued[_tor_key] = n + 1
                            lap.append(egress)
                            dbg("egress", relay=_tor_key,
                                delta="tor relay-level error -> re-queue (fresh circuit)")
                            continue
                    if isinstance(e, httpx.TransportError):
                        # Egress unreachable (DNS/connect/TLS — e.g. a relay whose
                        # platform drops this server's IP range). A dead pool member
                        # must not poison the request: short cooldown + next
                        # candidate. Mid-stream losses are treated as truncation —
                        # retrying would duplicate already-delivered output.
                        last_err = e
                        events.emit("egress_down", egress=egress.key, detail=(str(e) or type(e).__name__)[:140])
                        stats.egress_result(egress.key, False, (str(e) or type(e).__name__)[:140])
                        if translator.started:
                            for chunk in translator.truncated_chunks(f"connection lost: {e}"):
                                yield chunk
                            return
                        egress_pool.cooldown(egress.key, seconds=600)
                        continue
                    # UpstreamError (z.ai-level) — classify as before
                    _e = str(e).lower()
                    if egress.kind == "relay" and ("payment required" in _e or "deployment_disabled" in _e or (getattr(e, "code", None) == 404 and len(str(e)) < 80)):
                        last_err = e
                        egress_pool.cooldown(egress.key, seconds=86400)
                        stats.egress_result(egress.key, False, "relay dead (payment/disabled/404)")
                        events.emit("relay_dead", egress=egress.key)
                        dbg("egress", relay=egress.key, delta="relay dead (payment/disabled/404) -> 24h cooldown")
                        continue
                    _code = getattr(e, "code", None)
                    if egress.kind in ("relay",) and (
                        _code == 401 or _e.strip() in ("unauthorized", "unauthorized.\n")
                        or _e.startswith("unauthorized")
                    ):
                        last_err = e
                        egress_pool.cooldown(egress.key, seconds=86400)
                        stats.egress_result(egress.key, False, "relay auth failed (wrong/missing PROXY_KEY) — account NOT retired")
                        events.emit("relay_dead", egress=egress.key, detail="relay 401 — bad PROXY_KEY, not an account error")
                        dbg("egress", relay=egress.key, delta="relay 401 unauthorized (bad proxy key) -> 24h cooldown, account kept")
                        continue
                    last_err = e
                    action = _classify_upstream_error(e)
                    # The dashboard's retry-pattern box must FORCE rotation:
                    # a pattern-matched error that would otherwise bubble
                    # (unknown/4xx) rotates instead — that's what the box
                    # promises. Rotate-classified matches get the delay at
                    # the top of the account loop.
                    if action == "bubble" and _matches_retry_pattern(str(e)):
                        action = "rotate"
                    if action == "bubble":
                        yield _error_chunk(translator.model, translator.id, translator.created,
                                           f"upstream error: {e}", "upstream_error")
                        return
                    if action == "dead":
                        # Tokens expire after 1h now (z.ai, 2026-11) and the
                        # WAF/ip-block surface can masquerade as auth failure.
                        # VERIFY before benching: a token that still lists
                        # models is not dead — rotate instead. This is what
                        # stopped the pool from wiping itself out.
                        really_dead = True
                        try:
                            really_dead = not await _token_still_valid(zai, token)
                        except Exception:
                            really_dead = True
                        if really_dead:
                            zai.tokens.report_dead(token)
                            events.emit("account_dead", detail="token failed verification")
                        else:
                            dbg("account", delta="401 but token verifies — rotating, account kept")
                    elif action == "blocked":
                        # z.ai banned the account behind this token (USER_BLOCKED,
                        # unblock ~year 2125+ = permanent). Pause it in the DB so
                        # the pool stops cycling a guaranteed failure, then rotate.
                        from .db import pause_account_by_user_id
                        uid = _blocked_user_id(e)
                        aid = pause_account_by_user_id(uid or "", str(e))
                        zai.tokens.report_dead(token)  # drop the token from the ring too
                        events.emit("account_blocked", user_id=uid, account_id=aid)
                        stats.recent_error(f"USER_BLOCKED: paused account {uid} (id={aid})")
                        dbg("account", user_id=uid, account_id=aid,
                            delta="USER_BLOCKED -> paused + rotated")
                    else:
                        try: zai.tokens.report_error(token, str(e))
                        except Exception: pass
                    rotate_account = True
                    break  # stop retrying this account, rotate to the next
            else:
                # The egress lap ran to exhaustion — every candidate (tabs,
                # relays AND direct) was blocked by chat.z.ai's HTML page or
                # plain unreachable.
                events.emit("request_fail", model=model, reason="every egress failed")
                yield _error_chunk(translator.model, translator.id, translator.created,
                                   f"every egress failed (blocked or unreachable) "
                                   f"— cooled down; last: {last_err}",
                                   "ip_blocked")
                return
            if rotate_account:
                break  # leave the captcha round too — next account attempt
        else:
            # Inner loop ran out of captcha retries without an upstream error to
            # rotate on. Captcha is IP/request-bound, not account-bound, so trying
            # the rest of the pool would just burn mints — surface it now.
            events.emit("request_fail", model=model, reason="captcha rejected")
            yield _error_chunk(translator.model, translator.id, translator.created,
                               f"captcha rejected after {settings.captcha_retries + 1} attempts: {last_err}",
                               "captcha_failed")
            return

    # Every account in the rotation returned a transient/at-capacity error.
    # If what killed them all was quota/rate-limit exhaustion, shape the final
    # error OpenAI-style (type rate_limited) so well-behaved clients back off
    # instead of hammering — the non-streaming path maps it to HTTP 429.
    events.emit("request_fail", model=model, reason="all accounts failed")
    _final_type = "rate_limited" if _is_quota_error(last_err) else "upstream_error"
    yield _error_chunk(translator.model, translator.id, translator.created,
                       f"all {account_tries} account attempts failed (last: {last_err})",
                       _final_type)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@app.get("/health")
async def health() -> dict[str, Any]:
    st = getattr(app.state.captcha, "status", None)
    return {"status": "ok", "captcha_provider": settings.captcha_provider,
            "captcha_factory": st() if callable(st) else None,
            "registered_tokens": app.state.zai.tokens.has_registered,
            "coding_prompt": PROMPT_VERSION}


async def _get_models(app: FastAPI) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Return (upstream ids, id -> capability map), cached 5 min.

    Capabilities drive the suffix layer: they say whether a model can honour
    ``reasoning_effort`` / skip its thinking pass / search, so we only send flags
    upstream will accept. On failure we fall back to a known-good snapshot rather
    than an empty map, so suffixes keep working when /api/models is down."""
    zai: ZaiClient = app.state.zai
    now = time.time()
    if app.state.models_cache and now - app.state.models_cache_ts < 300:
        return app.state.models_cache, app.state.model_caps
    ids: list[str] = []
    caps: dict[str, dict[str, Any]] = {}
    try:
        token = await zai.tokens.get()
        for m in await zai.list_models(token):
            mid = m.get("id")
            if not mid:
                continue
            ids.append(mid)
            meta = (m.get("info") or {}).get("meta") or {}
            cap = dict(meta.get("capabilities") or {})
            # GLM-5.3-era addition: the model's own effort-level list lives OUTSIDE
            # capabilities, at info.meta.info.thinking_effort_level (["low","high",
            # "max"] for glm-5.3; absent for older models = the high/max default).
            levels = ((meta.get("info") or {}).get("thinking_effort_level")) or None
            if levels:
                cap["effort_levels"] = levels
            caps[mid] = cap
    except Exception:
        ids, caps = [], {}
    if not ids:
        # Live fetch failed. Serve the fallback list for THIS request but
        # DON'T cache it — a cached fallback is why the lineup went stale
        # (retired GLM-5.1 kept showing, new x-preview-l never appeared).
        # Retrying the live fetch every request costs one cheap GET and the
        # cache fills the moment any aux path works again.
        app.state.models_cache = None
        app.state.model_caps = {}
        app.state.models_cache_ts = 0.0
        return list(_FALLBACK_MODELS), {k: dict(v) for k, v in _FALLBACK_CAPS.items()}
    app.state.models_cache = ids
    app.state.model_caps = caps
    app.state.models_cache_ts = now
    return ids, caps


async def _get_model_ids(app: FastAPI) -> list[str]:
    """Live upstream model ids (see :func:`_get_models`)."""
    ids, _ = await _get_models(app)
    return ids


def _caps_for(model: str, caps: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Capability map for a resolved id, matched case-insensitively."""
    if model in caps:
        return caps[model]
    low = model.lower()
    for k, v in caps.items():
        if k.lower() == low:
            return v
    return None


@app.get("/v1/models")
async def list_models(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    _check_auth(authorization)
    now = time.time()
    ids, caps = await _get_models(app)
    # Advertise the suffixed variants too, so a client that can only pick from a
    # dropdown (Janitor AI et al.) can reach the reasoning/search modes at all.
    out: list[dict[str, Any]] = []
    for i in ids:
        for vid in variant_ids(i, _caps_for(i, caps)):
            out.append({"id": vid, "object": "model", "created": int(now), "owned_by": "z.ai"})
            # Also advertise the cd: prefix for coding bridge access.
            out.append({"id": f"{CODING_PREFIX}{vid}", "object": "model",
                        "created": int(now), "owned_by": "z.ai"})
    return {"object": "list", "data": out}


@app.post("/v1/chat/completions")
async def chat_completions(request: Request, authorization: str | None = Header(default=None)):
    _check_auth(authorization)
    try:
        body = await request.json()
    except Exception as e:  # noqa: BLE001 — malformed/missing JSON body
        raise HTTPException(
            status_code=400,
            detail=f"invalid JSON body: {e}. "
                   "On Windows CMD, quote the payload with escaped double quotes: "
                   "-d \"{\\\"model\\\":\\\"glm-4.7\\\",\\\"messages\\\":[...]}\"") from e

    ids, all_caps = await _get_models(app)
    # Detect the cd: prefix — coding mode activates the client-side tool bridge.
    requested_model = body.get("model", "")
    coding_mode = requested_model.startswith(CODING_PREFIX)
    clean_model = requested_model[len(CODING_PREFIX):] if coding_mode else requested_model

    # Peel any feature suffix off the id FIRST (glm-5.2-max -> glm-5.2 + effort=max),
    # then resolve what's left against the live lineup — a retired/unknown id
    # (e.g. glm-4.6 after the 1.1.67 refresh) otherwise 500s upstream.
    variant = parse_variant(clean_model, ids)
    model = _resolve_model(variant.model, ids)
    # strict model matching: 400 for unknown models when the toggle is on
    from .db import get_setting as _gs
    if _gs("strict_model_match", "0") == "1" and variant.model != model:
        return JSONResponse(status_code=400, content={"error": {
            "message": f"model {variant.model!r} not found (resolved to {model!r})",
            "type": "invalid_request_error", "code": "model_not_found"}})
    # strict model matching: 400 for unknown models when the toggle is on
    from .db import get_setting as _gs
    if _gs("strict_model_match", "0") == "1" and variant.model != model:
        return JSONResponse(status_code=400, content={"error": {
            "message": f"model {variant.model!r} not found (resolved to {model!r})",
            "type": "invalid_request_error", "code": "model_not_found"}})
    variant = apply_capabilities(variant, _caps_for(model, all_caps))

    # Echo back the id the client asked for (prefix included, suffix included) —
    # clients match the response model against what they sent.
    requested_id = variant.requested_id
    if coding_mode:
        requested_id = CODING_PREFIX + requested_id

    messages = body.get("messages") or []
    if not messages:
        raise HTTPException(status_code=400, detail="messages is required")

    # Dashboard prompt injections — operator-configured extra context applied
    # to every request (cd: and plain alike), position/role/model-filterable.
    messages = apply_injections(messages, requested_id or model)

    # ---- image bridge ----------------------------------------------------------
    # OpenAI-style data-URI images are uploaded to z.ai's files endpoint and
    # rewritten to file ids BEFORE anything else (coding fold, body build).
    messages = await _bridge_images(app, messages)

    # ---- coding bridge ---------------------------------------------------------
    tool_names: set[str] | None = None
    if coding_mode:
        # Fold any tool-result messages from prior turns FIRST, so the model
        # sees the context — even when the current turn carries no tools.
        messages = fold_tool_results(messages)
        tools = body.get("tools") or []
        if tools:
            # Register the tool names the parser is allowed to honour.
            tool_names = {t.get("function", t).get("name", "") for t in tools}
            tool_names.discard("")  # malformed entries with no name
            prompt = build_coding_prompt(tools)
            if prompt:
                # Append our protocol to the LAST system message so it's the
                # final instruction the model sees before the user turn.  The
                # client's own system prompt (e.g. ZCode's 10k-token behavioural
                # rules) stays intact ahead of ours, and the upstream's
                # fold_system_messages preserves the ordering.
                last_sys = max(
                    (i for i, m in enumerate(messages) if m.get("role") == "system"),
                    default=-1,
                )
                if last_sys >= 0:
                    messages[last_sys]["content"] = (
                        (messages[last_sys].get("content") or "") + "\n\n" + prompt
                    )
                else:
                    messages.insert(0, {"role": "system", "content": prompt})
                    last_sys = 0
                # Few-shot priming: a synthetic exchange right after the system
                # prompt in which the model has ALREADY accepted the protocol.
                # Models mimic their own prior turns — an explicit "understood,
                # I will use the native format" admission makes the first real
                # call far more likely to follow the format.  Injected
                # per-request; never returned to the client, so no duplication.
                messages[last_sys + 1:last_sys + 1] = [
                    {"role": "user", "content": (
                        "[protocol reminder] Call tools this session in your "
                        "natural chat style: a JSON call object in a fenced "
                        "json block, or an XML invoke block. Confirm you "
                        "understand.")},
                    {"role": "assistant", "content": (
                        "Understood. I will emit every tool call as a JSON "
                        "object in a fenced json block, I have all the "
                        "listed tools available, and I will keep calling them "
                        "autonomously until the task is fully done.")},
                ]
    # ---------------------------------------------------------------------------

    stream = bool(body.get("stream", False))
    # thinking: default on; clients can disable with enable_thinking=false or
    # request a level via reasoning_effort. A model-id suffix WINS over the body —
    # it's the more specific, deliberate signal, and it's the only lever clients
    # like Janitor AI have (they can't set body fields at all).
    enable_thinking = bool(body.get("enable_thinking", True))
    reasoning_effort = body.get("reasoning_effort")
    web_search = bool(body.get("web_search", False))
    mcp_servers: list[str] | None = None
    model_caps = _caps_for(model, all_caps)
    if variant.thinking is not None:
        enable_thinking = variant.thinking
    if variant.effort is not None:
        reasoning_effort = variant.effort
    if variant.search is not None:
        web_search = variant.search
    if variant.servers is not None:
        # Explicit MCP server selection (-deepsearch): the servers drive the
        # search, so the auto_web_search toggle stays off — that mirrors the
        # UI's own split (advanced-search pairs with auto_web_search;
        # deep-web-search is selected on its own).
        mcp_servers = list(variant.servers)
        web_search = False
    if not enable_thinking:
        reasoning_effort = None  # upstream only accepts a level alongside thinking
    if reasoning_effort is not None:
        if reasoning_effort == "medium":
            reasoning_effort = "high"  # OpenAI's o-series scale has no z.ai equivalent
        allowed = effort_levels(model_caps)
        if reasoning_effort not in (allowed or REASONING_LEVELS):
            reasoning_effort = None  # level this model doesn't offer — drop, don't 4xx
    params = _openai_params(body)

    cid = "chatcmpl-" + uuid.uuid4().hex
    created = int(time.time())
    include_usage = bool((body.get("stream_options") or {}).get("include_usage")) or not stream
    _param_map = build_param_map(body.get("tools") or []) if tool_names else None
    tool_parser = ToolParser(tool_names, param_map=_param_map) if tool_names else None

    # ---- always-tool fallback (toggleable) -------------------------------------
    # ON: a cd: response that ends with NO tool call gets a synthetic nudge
    # call injected, so the loop can't die silently.  Escalating, stateless
    # (derived from the request's own history) — see coding.py _nudge_level.
    fallback_nudge = None
    if coding_mode and tool_names:
        try:
            from .db import get_setting
            if (get_setting("always_tool_fallback", "0") or "0") == "1":
                _pre_msgs = fold_tool_results(messages)
                _level = _nudge_level(_pre_msgs)
                if _level < 2:  # 2+ prior nudges: pass through raw (no spin)
                    def fallback_nudge(level: int = _level,  # noqa: E731
                                       msgs: list = messages, current: str = ""):
                        # Prefer THIS turn's text (translator buffers) — the
                        # input history's last assistant message is a PRIOR
                        # turn and makes you_said quote the wrong thing.
                        last = (current or "")[:400]
                        if not last:
                            for m in reversed(msgs):
                                if m.get("role") == "assistant":
                                    last = (m.get("content") or "")[:400]
                                    break
                        return build_nudge_call(level, last)
        except Exception:
            pass

    translator = OpenAITranslator(requested_id or model, cid, created,
                                  include_usage=include_usage,
                                  tool_parser=tool_parser,
                                  fallback_nudge=fallback_nudge)
    dbg("request", model=requested_id or model, coding=coding_mode,
        upstream_model=model, stream=stream,
        tools=(sorted(tool_names) if tool_names else None),
        thinking=enable_thinking, effort=reasoning_effort,
        fallback=bool(fallback_nudge),
        messages=[{"role": m.get("role"), "len": len(m.get("content") or ""),
                   "head": _cut(m.get("content") or "", 300)}
                  for m in messages])
    _stats_start = stats.request_start(
        requested_id or model, coding=coding_mode, stream=stream,
        search=bool(web_search or mcp_servers))

    if stream:
        async def event_stream() -> AsyncIterator[str]:
            try:
                async for chunk in _attempt_streams(
                    app, model=model, messages=messages, enable_thinking=enable_thinking,
                    reasoning_effort=reasoning_effort, params=params, translator=translator,
                    web_search=web_search, mcp_servers=mcp_servers,
                ):
                    d = (chunk.get("choices") or [{}])[0].get("delta") or {}
                    dbg("out", finish=(chunk.get("choices") or [{}])[0].get("finish_reason"),
                        content=_cut(d.get("content") or ""),
                        tool_calls=_cut(d.get("tool_calls"), 400),
                        error=_cut(chunk.get("error"), 400) if "error" in chunk else None)
                    yield _sse(chunk)
                yield "data: [DONE]\n\n"
            finally:
                stats.request_done(_stats_start)

        return StreamingResponse(event_stream(), media_type="text/event-stream",
                                 headers={"X-Resolved-Model": model, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # non-streaming: drive the same path, discard intermediate chunks, aggregate.
    err: dict[str, Any] | None = None
    try:
        async for chunk in _attempt_streams(
            app, model=model, messages=messages, enable_thinking=enable_thinking,
            reasoning_effort=reasoning_effort, params=params, translator=translator,
            web_search=web_search, mcp_servers=mcp_servers,
        ):
            if "error" in chunk:
                err = chunk["error"]
    finally:
        stats.request_done(_stats_start)
    if err:
        # A truncation error still has real content attached — returning a bare 502
        # would throw away an answer the user already paid for. Hand back what we
        # got, flagged as incomplete, so a client can use or retry it.
        if err.get("type") == "truncated" and translator.answer_text:
            obj = translator.completion_object()
            obj["error"] = err
            for ch in obj.get("choices") or []:
                ch["finish_reason"] = "length"
            return JSONResponse(content=obj)
        if err.get("type") == "rate_limited":
            # OpenAI semantics: 429 + Retry-After so clients back off cleanly.
            return JSONResponse(status_code=429, headers={"Retry-After": "60"},
                                content={"error": err})
        return JSONResponse(status_code=502, content={"error": err})
    obj = translator.completion_object()
    obj["_resolved_model"] = model
    return JSONResponse(content=obj)
