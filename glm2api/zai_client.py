"""Low-level client for chat.z.ai's /api/v2 completion endpoint.

Responsibilities: mint/track upstream JWTs, build the fingerprint query string and
the v2 request body, sign the request, open the SSE stream, and surface a
``CaptchaRejected`` signal when the upstream demands a fresh captcha so the caller
can retry with a new token.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from typing import Any, AsyncIterator
from urllib.parse import urlencode

import httpx

from .config import settings
from .proxies import proxy_manager
from .relays import (
    curl_available,
    egress_pool,
    looks_like_block_page,
    relay_auth_headers,
    relay_get,
    relay_request,
    relay_request_url,
    relay_stream,
)
from .signing import sign_request


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class UpstreamError(Exception):
    def __init__(self, detail: Any, code: Any = None):
        super().__init__(str(detail))
        self.detail = detail
        self.code = code


class CaptchaRejected(UpstreamError):
    """Upstream returned FRONTEND_CAPTCHA_REQUIRED — retry with a fresh captcha."""


class ModelAccessError(UpstreamError):
    """Token tier too low for the requested model."""


class IPBlocked(UpstreamError):
    """Upstream answered with its HTML block page instead of a JSON error /
    429 — the egress IP got rate-limited by call frequency. The caller cools
    the egress down for a day and rotates to the next one."""


class TruncatedStream(UpstreamError):
    """Upstream errored (or hung up) partway through the answer.

    Distinct from UpstreamError because content may ALREADY have been streamed to
    the client: retrying would duplicate it, so the caller must surface this rather
    than rotate. ``partial`` says whether answer text (not just reasoning) had
    started — if it hadn't, a retry is still safe.
    """

    def __init__(self, detail: Any, code: Any = None, partial: bool = False):
        super().__init__(detail, code)
        self.partial = partial


# --------------------------------------------------------------------------- #
# JWT helpers
# --------------------------------------------------------------------------- #
def _b64url_decode(seg: str) -> bytes:
    seg += "=" * (-len(seg) % 4)
    return base64.urlsafe_b64decode(seg)


def jwt_payload(token: str) -> dict[str, Any]:
    try:
        return json.loads(_b64url_decode(token.split(".")[1]))
    except Exception:
        return {}


def user_id_of(token: str) -> str:
    return jwt_payload(token).get("id", "")


# --------------------------------------------------------------------------- #
# SSE parsing
# --------------------------------------------------------------------------- #
async def iter_sse_objects(byte_iter: AsyncIterator[bytes]) -> AsyncIterator[dict[str, Any]]:
    """Yield parsed JSON objects from an SSE byte stream (frames split on \\n\\n)."""
    buf = b""
    async for chunk in byte_iter:
        buf += chunk
        while b"\n\n" in buf:
            frame, buf = buf.split(b"\n\n", 1)
            for line in frame.split(b"\n"):
                if line.startswith(b"data:"):
                    payload = line[5:].strip()
                    if not payload or payload == b"[DONE]":
                        continue
                    try:
                        yield json.loads(payload.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        continue
    # trailing frame without a terminating blank line
    if buf.strip():
        for line in buf.split(b"\n"):
            if line.startswith(b"data:"):
                payload = line[5:].strip()
                if payload and payload != b"[DONE]":
                    try:
                        yield json.loads(payload.decode("utf-8", "replace"))
                    except json.JSONDecodeError:
                        pass


# --------------------------------------------------------------------------- #
# Aux upstream GETs (guest mint, model list) — relay-aware
# --------------------------------------------------------------------------- #
async def aux_get(path: str, headers: dict[str, str], get_client) -> httpx.Response:
    """GET an upstream aux endpoint, trying the egress pool's relays first and
    falling back to the direct connection. An HTML block page cools the relay
    down and moves on; the first non-block response is returned as-is (caller
    handles its status). Network errors also rotate to the next option."""
    options: list[str | None] = list(egress_pool.aux_relays()) + [None]  # None = direct
    last: Exception | None = None
    for relay in options:
        url = f"{settings.upstream_base}{path}"
        hdrs = dict(headers)
        if relay:
            url = relay_request_url(relay, url)
            hdrs.update(relay_auth_headers(relay))
        try:
            if relay and curl_available():
                r = await relay_get(url, hdrs, timeout=30.0)  # Chrome TLS — see relay_stream
            else:
                r = await get_client().get(url, headers=hdrs)
        except httpx.HTTPError as e:
            last = e
            continue
        if looks_like_block_page(r.headers.get("content-type", ""), ""):
            if relay:
                egress_pool.cooldown(f"relay:{relay}")
            last = IPBlocked("HTML block page on aux request", code=r.status_code)
            continue
        return r
    if last is not None:
        raise last
    raise UpstreamError("no aux egress available", code=502)


async def upload_image_file(token: str, png: bytes, filename: str,
                            get_client) -> dict[str, Any]:
    """Upload one image to z.ai via POST /api/v1/files/ (multipart) and return
    the parsed JSON (its `id` is what an image_url part references). Raises
    UpstreamError on any failure. Registered tokens only — the guest tier is
    401'd (verified live 2026-08-28)."""
    import uuid as _uuid

    boundary = _uuid.uuid4().hex
    body = (
        ("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
         "filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n"
         % (boundary, filename)).encode()
        + png + ("\r\n--%s--\r\n" % boundary).encode())
    path = "/api/v1/files/"
    options: list[str | None] = list(egress_pool.aux_relays()) + [None]
    last: Exception | None = None
    for relay in options:
        url = f"{settings.upstream_base}{path}"
        hdrs = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": settings.user_agent,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Origin": settings.upstream_base,
            "Referer": settings.upstream_base + "/",
        }
        if relay:
            url = relay_request_url(relay, url)
            hdrs.update(relay_auth_headers(relay))
        try:
            if relay and curl_available():
                r = await relay_request(
                    url, headers=hdrs, data=body,
                    timeout=60.0)
                status, ct, payload = (r.status_code,
                                       r.headers.get("content-type", ""),
                                       await r.aread())
            else:
                rc = await get_client().post(url, headers=hdrs, content=body)
                status, ct, payload = (rc.status_code,
                                       rc.headers.get("content-type", ""),
                                       rc.content)
        except httpx.HTTPError as e:
            last = e
            continue
        if looks_like_block_page(ct, ""):
            if relay:
                egress_pool.cooldown(_aux_key_of(relay))
            last = IPBlocked("HTML block page on upload", code=status)
            continue
        if status >= 400:
            raise UpstreamError(
                payload.decode("utf-8", "replace")[:200] or f"upload HTTP {status}",
                code=status)
        try:
            return json.loads(payload.decode("utf-8", "replace"))
        except (ValueError, TypeError) as e:
            last = UpstreamError(f"upload returned non-JSON: {e}", code=status)
            continue
    if last is not None:
        raise last
    raise UpstreamError("no upload egress available", code=502)


def _aux_key_of(relay: str) -> str:
    """Cooldown key matching aux_relays()' convention for a relay line."""
    return f"tor-relay:{relay}" if relay in egress_pool.tor_relays() else f"relay:{relay}"


# --------------------------------------------------------------------------- #
# Tokens
# --------------------------------------------------------------------------- #
class TokenManager:
    """Provides upstream JWTs.  Uses configured registered tokens if present,
    otherwise mints anonymous guest tokens (guest can only reach glm-4.7)."""

    def __init__(self, get_client):
        self._get_client = get_client  # callable -> current httpx.AsyncClient
        self._registered = list(settings.upstream_tokens)
        self._rr = 0
        self._guest: str | None = None
        # AccountManager instance (DB-backed registered-token pool); set at startup.
        self.pool = None

    @property
    def has_registered(self) -> bool:
        if self.pool is not None:
            try:
                if self.pool.pool_summary()["active"] > 0:
                    return True
            except Exception:
                pass
        return bool(self._registered)

    async def _mint_guest(self) -> str:
        r = await aux_get(
            "/api/v1/auths/",
            headers={"User-Agent": settings.user_agent, "Accept": "application/json"},
            get_client=self._get_client,
        )
        r.raise_for_status()
        return r.json()["token"]

    async def get(self, *, force_refresh: bool = False) -> str:
        if self.pool is not None:
            picked = self.pool.next_token()
            if picked:
                return picked[0]
        if self._registered:
            tok = self._registered[self._rr % len(self._registered)]
            self._rr += 1
            return tok
        if self._guest is None or force_refresh:
            self._guest = await self._mint_guest()
        return self._guest

    def active_count(self) -> int:
        """How many upstream identities we can rotate across. Drives the
        account-rotation budget in the server: a registered DB pool reports its
        active rows; otherwise the env-token list; 0 means guest-only (no ring)."""
        if self.pool is not None:
            try:
                n = self.pool.pool_summary().get("active", 0)
                if n:
                    return n
            except Exception:
                pass
        return len(self._registered)

    def report_dead(self, token: str) -> None:
        """Mark a token's account dead so the pool stops handing it out (e.g. a
        401 — token expired/invalid). No-op for env-token / guest mode."""
        if self.pool is not None:
            try:
                self.pool.report_dead(token)
            except Exception:
                pass

    def token_expires_in(self, token: str) -> float | None:
        """Seconds until the JWT expires, or None if it has no exp claim.

        Since 2026-11 chat.z.ai registered tokens carry a 1-hour ``exp`` (guest
        tokens still don't). Callers use this to pre-emptively re-login instead
        of eating a 401 mid-request."""
        try:
            exp = jwt_payload(token).get("exp")
            if isinstance(exp, (int, float)) and exp:
                return exp - time.time()
        except Exception:
            pass
        return None

    def report_error(self, token: str, error: str = "") -> None:
        """Forward a per-account error to the DB-backed pool (fail counters,
        last_error, auto-pause). Was MISSING — the server's calls hit
        AttributeError inside swallowed try/excepts, which is why the
        dashboard never showed account error/request counts."""
        if self.pool is not None:
            try:
                self.pool.report_error(token, error)
            except Exception:
                pass

    def report_success(self, token: str) -> None:
        """Forward a success to the pool (total_requests++, error-streak reset)."""
        if self.pool is not None:
            try:
                self.pool.report_success(token)
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# Request building
# --------------------------------------------------------------------------- #
def _msg_text(content: Any) -> str:
    """Flatten an OpenAI message ``content`` (str or list-of-parts) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            p.get("text", "") for p in content
            if isinstance(p, dict) and p.get("type") == "text"
        )
    return ""


def _last_user_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            return _msg_text(m.get("content")).strip()
    return ""


def fold_system_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """chat.z.ai's web completion endpoint **ignores ``role: "system"`` messages** — its
    own UI never sends one, so the backend just drops them (verified: a system-only
    instruction has zero effect). To make GLM actually honour a system prompt, fold all
    system messages into the conversation: concatenate their text and **emit it as a
    standalone first user message** ahead of everything else.

    Why standalone instead of prepending to the first user turn: RP frontends open
    with system (character card) + assistant (greeting) + user (first reply), and the
    fused shape made the user turn read like a fresh persona-prompt opener — the
    model answered as if the chat was just starting instead of continuing from the
    greeting. As its own leading user turn the card reads as scene setup, the
    greeting stays the model's own prior turn, and the user's reply is a true
    follow-up. Consecutive user turns are accepted upstream (verified live).

    Non-system messages are passed through untouched and order is preserved, so normal
    requests (no system role) are returned unchanged.
    """
    sys_text = "\n\n".join(
        t for m in messages if m.get("role") == "system"
        for t in (_msg_text(m.get("content")).strip(),) if t
    )
    if not sys_text:
        return messages  # nothing to fold — leave as-is

    rest = [m for m in messages if m.get("role") != "system"]
    return [{"role": "user", "content": sys_text}, *rest]


def build_fingerprint_query(token: str, user_id: str, ts_ms: int, request_id: str) -> dict[str, str]:
    """Mirror the browser fingerprint query.  Only timestamp/requestId/user_id/
    signature_timestamp are actually signed; the rest mimics a real client."""
    return {
        "timestamp": str(ts_ms),
        "requestId": request_id,
        "user_id": user_id,
        "version": "0.0.1",
        "platform": "web",
        "token": token,
        "user_agent": settings.user_agent,
        "language": "en-US",
        "languages": "en-US",
        "timezone": "Asia/Dhaka",
        "cookie_enabled": "true",
        "screen_width": "360",
        "screen_height": "800",
        "screen_resolution": "360x800",
        "viewport_height": "656",
        "viewport_width": "360",
        "viewport_size": "360x656",
        "color_depth": "24",
        "pixel_ratio": "2",
        "current_url": f"{settings.upstream_base}/",
        "pathname": "/",
        "search": "",
        "hash": "",
        "host": "chat.z.ai",
        "hostname": "chat.z.ai",
        "protocol": "https:",
        "referrer": "",
        "title": "Z.ai",
        "timezone_offset": "-360",
        "is_mobile": "true",
        "is_touch": "true",
        "max_touch_points": "2",
        "browser_name": "Chrome",
        "os_name": "Android",
        "signature_timestamp": str(ts_ms),
    }


def build_body(
    model: str,
    messages: list[dict[str, Any]],
    prompt: str,
    *,
    enable_thinking: bool,
    reasoning_effort: str | None,
    params: dict[str, Any] | None,
    captcha_param: str | None,
    web_search: bool = False,
    mcp_servers: list[str] | None = None,
) -> dict[str, Any]:
    # chat.z.ai HANGS on null message content (connection idles past every
    # timeout, no error) — the OpenAI wire allows content:null on assistant
    # tool_call turns and some clients send it on user turns too. Empty STRING
    # content is accepted upstream, so normalise nulls before the body is built.
    # This is the single choke point every request path goes through.
    if any(m.get("content") is None for m in messages):
        messages = [{**m, "content": ""} if m.get("content") is None else m
                    for m in messages]
    # v2 API: every message needs an id; the body references the LAST user
    # message's id as current_user_message_id. The FE assigns client-side
    # uuids; do the same (and reuse any id the client already sent).
    messages = [dict(m) for m in messages]
    for m in messages:
        if not m.get("id"):
            m["id"] = str(uuid.uuid4())
    last_user_msg_id = next(
        (m["id"] for m in reversed(messages) if m.get("role") == "user"), None)
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    features: dict[str, Any] = {
        "image_generation": False,
        # NOT the search toggle: chat.z.ai's own UI hardcodes web_search to false
        # and drives search via auto_web_search + the advanced-search MCP server.
        "web_search": False,
        "auto_web_search": bool(web_search),
        "preview_mode": True,
        "flags": [],
        "vlm_tools_enable": False,
        "vlm_web_search_enable": False,
        "vlm_website_mode": False,
        "enable_thinking": enable_thinking,
    }
    if enable_thinking and reasoning_effort:
        features["reasoning_effort"] = reasoning_effort

    body: dict[str, Any] = {
        "stream": True,
        "model": model,
        "messages": messages,
        "signature_prompt": prompt,
        "params": params or {},
        "extra": {},
        "features": features,
        "variables": {
            "{{USER_NAME}}": "User",
            "{{USER_LOCATION}}": "Unknown",
            "{{CURRENT_DATETIME}}": now,
            "{{CURRENT_DATE}}": now.split(" ")[0],
            "{{CURRENT_TIME}}": now.split(" ")[1],
            "{{CURRENT_WEEKDAY}}": time.strftime("%A", time.localtime()),
            "{{CURRENT_TIMEZONE}}": "Asia/Dhaka",
            "{{USER_LANGUAGE}}": "en-US",
        },
        "chat_id": str(uuid.uuid4()),
        "id": str(uuid.uuid4()),
        # v2 (FE 1.2.x) requires the last user message to carry an id and the
        # body to reference it — else HTTP 400 MISSING_MESSAGE_ID.
        "current_user_message_id": last_user_msg_id,
        "current_user_message_parent_id": None,
        "background_tasks": {"title_generation": False, "tags_generation": False},
    }
    if mcp_servers:
        # Explicit server selection (e.g. -deepsearch): sent top-level, and it
        # REPLACES the advanced-search default — the UI never stacks the two.
        body["mcp_servers"] = list(mcp_servers)
    elif web_search:
        # Top-level (NOT inside features) — mirrors the UI, which appends
        # advanced-search to mcp_servers when the search toggle is on.
        body["mcp_servers"] = ["advanced-search"]
    if captcha_param:
        body["captcha_verify_param"] = captcha_param
    return body


def _browser_fetch_headers() -> dict[str, str]:
    """Headers a real Chrome `fetch()` sends that a bare HTTP client omits.

    chat.z.ai is behind Aliyun's anti-bot/WAF. From a flagged egress (e.g. a
    proxy IP) it lets a real browser through but **405-blocks a raw client** that
    is missing the Client-Hint / Sec-Fetch signals. Mirroring them makes the
    completion POST look like the in-page XHR the WAF expects. Derived from the
    configured User-Agent so the hints stay consistent with it."""
    ua = settings.user_agent
    m = re.search(r"Chrome/(\d+)", ua)
    ver = m.group(1) if m else "143"
    is_mobile = "Mobile" in ua or "Android" in ua
    if "Android" in ua:
        platform = "Android"
    elif "Windows" in ua:
        platform = "Windows"
    elif "Mac OS" in ua or "Macintosh" in ua:
        platform = "macOS"
    else:
        platform = "Linux"
    return {
        "Accept-Language": "en-US,en;q=0.9",
        "sec-ch-ua": f'"Chromium";v="{ver}", "Google Chrome";v="{ver}", "Not?A_Brand";v="99"',
        "sec-ch-ua-mobile": "?1" if is_mobile else "?0",
        "sec-ch-ua-platform": f'"{platform}"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "priority": "u=1, i",
        "Referer": f"{settings.upstream_base}/",
    }


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class ZaiClient:
    def __init__(self):
        self._client: httpx.AsyncClient | None = None
        self._client_proxy: Any = "__unset__"  # proxy URL the current client was built with
        self.tokens = TokenManager(self._get_client)

    def _get_client(self) -> httpx.AsyncClient:
        """Return the httpx client, (re)building it when the active proxy changes so
        proxy toggles from the dashboard take effect without a restart."""
        url = proxy_manager.httpx_url()  # None => direct
        if self._client is None or url != self._client_proxy:
            old = self._client
            # Pin the socket to IPv4: workers.dev relays resolve AAAA-first and
            # containers without an IPv6 route (HF Spaces) then fail with a bare
            # ConnectError. All our targets (chat.z.ai, relays) are dual-stack.
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(settings.request_timeout, connect=20.0),
                http2=False,
                transport=httpx.AsyncHTTPTransport(proxy=url, local_address="0.0.0.0"),
            )
            self._client_proxy = url
            if old is not None:
                try:
                    asyncio.ensure_future(old.aclose())
                except Exception:
                    pass
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()

    async def list_models(self, token: str) -> list[dict[str, Any]]:
        r = await aux_get(
            "/api/models",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": settings.user_agent,
                "X-Region": settings.region,
            },
            get_client=self._get_client,
        )
        r.raise_for_status()
        return r.json().get("data", [])

    async def stream_completion(
        self,
        *,
        token: str,
        model: str,
        messages: list[dict[str, Any]],
        enable_thinking: bool,
        reasoning_effort: str | None,
        params: dict[str, Any] | None,
        captcha_param: str | None,
        web_search: bool = False,
        mcp_servers: list[str] | None = None,
        relay: str | None = None,
        proxy: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Open the upstream SSE stream and yield inner ``chat:completion`` data
        objects.  Raises CaptchaRejected/ModelAccessError/IPBlocked/UpstreamError
        if the upstream reports an error before any content is produced.

        ``relay`` routes the request through one of the reverse-proxy workers
        (CF / Vercel / Railway) so it leaves from that platform's egress IP
        instead of the server's own.  ``proxy`` sends the request through a
        SOCKS URL (one Tor circuit) on the Chrome-TLS session, so chat.z.ai
        sees that circuit's exit IP."""
        uid = user_id_of(token)
        ts = int(time.time() * 1000)
        request_id = str(uuid.uuid4())
        # chat.z.ai ignores role:"system"; fold it to a standalone first user
        # turn so GLM obeys it (and RP greetings stay the model's own prior turn).
        messages = fold_system_messages(messages)
        prompt = _last_user_text(messages)
        sig = sign_request(prompt, request_id, uid, ts)
        query = build_fingerprint_query(token, uid, ts, request_id)
        body = build_body(
            model, messages, prompt,
            enable_thinking=enable_thinking,
            reasoning_effort=reasoning_effort,
            params=params,
            captcha_param=captcha_param,
            web_search=web_search,
            mcp_servers=mcp_servers,
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "*/*",
            "X-FE-Version": settings.fe_version,
            "X-Region": settings.region,
            "X-Signature": sig,
            "User-Agent": settings.user_agent,
            "Origin": settings.upstream_base,
            **_browser_fetch_headers(),  # Client-Hints + Sec-Fetch so Aliyun anti-bot doesn't 405 us
        }
        if relay:
            # Fold the fingerprint query into the target URL — relays take the
            # whole target as one ?url= parameter (query mode, the interface all
            # three platforms share) and forward every other header as-is.
            target = f"{settings.upstream_base}/api/v2/chat/completions?{urlencode(query)}"
            url = relay_request_url(relay, target)
            headers.update(relay_auth_headers(relay))
            query = None
        elif proxy:
            # Tor circuit: same target as direct, but the POST rides the
            # circuit's SOCKS URL on the Chrome-TLS session (curl_cffi), so
            # chat.z.ai sees the circuit's exit IP. curl_cffi wants the query
            # inline, so fold it exactly like the relay path does.
            url = f"{settings.upstream_base}/api/v2/chat/completions?{urlencode(query)}"
            query = None
        else:
            url = f"{settings.upstream_base}/api/v2/chat/completions"

        # ALL requests go out with Chrome-impersonating TLS (curl_cffi):
        # - relays: Cloudflare's edge drops Python-shaped ClientHellos to
        #   *.workers.dev from datacenter IPs before any HTTP exchange
        # - direct/tor: chat.z.ai's Aliyun WAF 405-blocks completion POSTs
        #   from non-Chrome TLS fingerprints (plain httpx = Python TLS is
        #   always blocked since 2026-11). The fingerprint query alone is not
        #   enough; the ClientHello must match a current Chrome too.
        # A Tor request rides its circuit's own per-circuit session. Same
        # response surface, same error types — the SSE consumer is identical.
        if curl_available():
            # Direct path: fold the fingerprint query into the URL (curl_cffi
            # has no params= argument) exactly like the relay/tor paths.
            if not relay and not proxy and query:
                url = f"{settings.upstream_base}/api/v2/chat/completions?{urlencode(query)}"
                query = None
            cm = relay_stream(url, headers=headers, data=json.dumps(body).encode(),
                              timeout=settings.request_timeout, proxy=proxy)
        else:
            cm = self._get_client().stream(
                "POST", url, params=query, headers=headers, content=json.dumps(body))

        yielded = False
        answered = False   # an ANSWER chunk arrived (thinking alone doesn't count)
        completed = False  # upstream signalled done
        async with cm as resp:
            if resp.status_code == 401:
                raise UpstreamError("unauthorized (token expired/invalid)", code=401)
            # z.ai's per-IP rate limit doesn't answer 429 or a JSON error — it
            # returns a big HTML page. Catch it before anything else so the
            # caller can cool this egress down and rotate to another IP.
            ctype = resp.headers.get("content-type", "")
            if looks_like_block_page(ctype, ""):
                raise IPBlocked(
                    f"chat.z.ai returned an HTML block page (HTTP {resp.status_code})",
                    code=resp.status_code)
            if resp.status_code >= 400:
                # Surface ALL upstream errors, not just JSON ones. chat.z.ai returns a
                # plain-text "Internal Server Error" (500) for e.g. an unknown model id;
                # if we don't raise here it falls through to an empty SSE stream and the
                # client sees a silent "no response" instead of a real error.
                raw = (await resp.aread()).decode("utf-8", "replace").strip()
                if looks_like_block_page(ctype, raw):
                    raise IPBlocked(
                        f"chat.z.ai returned an HTML block page (HTTP {resp.status_code})",
                        code=resp.status_code)
                detail: Any = raw or f"upstream HTTP {resp.status_code}"
                if resp.headers.get("content-type", "").startswith("application/json"):
                    try:
                        j = json.loads(raw)
                        # Keep the fallback if the JSON carries an EMPTY error (z.ai
                        # sometimes sends {"error": ""} / null) — otherwise the caller
                        # reports a blank "upstream error: " with nothing actionable.
                        picked = j.get("error") or j.get("detail")
                        detail = picked if picked else (j or detail)
                    except Exception:
                        pass
                if not str(detail).strip():
                    detail = f"upstream HTTP {resp.status_code} (empty error body)"
                raise UpstreamError(detail, code=resp.status_code)

            async for obj in iter_sse_objects(resp.aiter_bytes()):
                if obj.get("type") != "chat:completion":
                    continue
                data = obj.get("data") or {}
                if not isinstance(data, dict):
                    continue
                err = data.get("error")
                if err:
                    # `error` is usually a dict but can arrive as a bare string.
                    if isinstance(err, dict):
                        code = err.get("code") or err.get("error_code")
                        detail = err.get("detail") or err.get("message") or err
                    else:
                        code, detail = None, err
                    if not str(detail).strip():
                        detail = f"upstream reported an error with no message (code={code})"
                    if not yielded:
                        if code in ("FRONTEND_CAPTCHA_REQUIRED", "CAPTCHA_VERIFICATION_FAILED"):
                            raise CaptchaRejected(detail, code=code)
                        if code == 403 or "user level" in str(detail).lower():
                            raise ModelAccessError(detail, code=code)
                        raise UpstreamError(detail, code=code)
                    if completed:
                        # Genuinely spurious: the answer already finished (e.g. a
                        # temporary-chat INTERNAL_ERROR fired after `done`). Ignore.
                        continue
                    # An error MID-ANSWER truncates the reply. Swallowing it (as we
                    # used to, for any error once ANY chunk had arrived — including
                    # a thinking chunk) ended the stream with finish_reason "stop",
                    # so a cut-off answer was indistinguishable from a complete one.
                    # Surface it: the caller decides whether to rotate or report.
                    raise TruncatedStream(detail, code=code, partial=answered)
                if data.get("phase") == "answer" or data.get("done"):
                    answered = answered or data.get("phase") == "answer"
                if data.get("done"):
                    completed = True
                yield data
                yielded = True

        # The SSE body ended. Upstream normally closes with a done:true / phase
        # "done" object; if it didn't, the connection dropped mid-answer and the
        # caller would otherwise emit finish_reason "stop" on a partial (or empty)
        # reply — the "sometimes I get nothing / it cuts off" failure. Say so.
        if not completed:
            raise TruncatedStream(
                "upstream closed the stream without completing the answer",
                code=502, partial=answered)
