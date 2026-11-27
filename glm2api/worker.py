"""Browser-worker hub.

A *worker* is a tab the operator keeps open on the Space's own origin (served at
``/worker``). It connects back over a WebSocket and registers here. When a
completion request arrives, the server hands the upstream job to a connected
worker, which runs the chat.z.ai call from the OPERATOR's browser IP (via
``browser/glm-client.js``) and streams the raw upstream ``data`` objects back. The
server feeds those into its normal OpenAI translator + account-rotation logic.

Net effect: chat.z.ai sees a residential IP instead of the datacenter Space IP,
with zero per-client integration — any OpenAI client just uses ``/v1`` as usual.
If no worker is connected the server transparently falls back to its own egress.

The dispatch generator deliberately mirrors ``ZaiClient.stream_completion``: it
raises ``CaptchaRejected``/``ModelAccessError``/``UpstreamError`` ONLY before the
first yielded chunk, so the existing rotation/captcha-retry logic in
``server._attempt_streams`` works unchanged. Once content has streamed a failure
becomes a ``TruncatedStream`` instead — retrying would duplicate output, so the
server closes the response out as incomplete rather than silently presenting a
half answer as finished.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, AsyncIterator

from . import events
from .zai_client import CaptchaRejected, IPBlocked, ModelAccessError, TruncatedStream, UpstreamError


class _Job:
    __slots__ = ("queue",)

    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()


def _map_error(msg: dict) -> UpstreamError:
    """Map a worker error frame to the same exception types the server already
    classifies for account rotation."""
    kind = msg.get("kind")
    detail = msg.get("detail") or msg.get("error") or "worker error"
    code = msg.get("code")
    if kind == "captcha":
        return CaptchaRejected(detail, code=code or "FRONTEND_CAPTCHA_REQUIRED")
    if kind == "blocked":
        return IPBlocked(detail, code=code or 403)
    if kind == "model_access":
        return ModelAccessError(detail, code=code or 403)
    if kind == "auth":
        return UpstreamError(detail, code=401)
    return UpstreamError(detail, code=code or 502)


# A worker that hasn't sent ANY frame for this long is treated as frozen and
# skipped when picking. Background tabs get their timers throttled hard (Chrome
# clamps hidden-tab timers to ~1/min, and after 5 minutes applies "intensive
# throttling"), so a tab can hold its socket open while being unable to run our
# job handler. The server pings every PING_INTERVAL and a live tab answers from
# the WS message event; missing several in a row means the tab is not executing.
STALE_AFTER = 75.0
PING_INTERVAL = 20.0


class Worker:
    """One connected browser tab."""

    def __init__(self, ws: Any, agent: str = "") -> None:
        self.ws = ws
        self.agent = agent
        self.id = uuid.uuid4().hex[:8]
        self.ip = ""  # public egress IP the tab reports in its hello frame
        self.proto = 0  # page protocol version from the hello frame (0 = pre-handshake page)
        self.served = 0
        self.failed = 0
        self._send_lock = asyncio.Lock()
        self._jobs: dict[str, _Job] = {}
        self.last_seen = time.monotonic()

    @property
    def key(self) -> str:
        """Cooldown key: by IP when the tab reported one (several tabs behind
        one connection share a block), else by the tab's ephemeral id."""
        return f"worker:{self.ip}" if self.ip else f"worker:{self.id}"

    @property
    def supports_mint(self) -> bool:
        """Whether the tab's page code understands mint-only jobs. A tab opened
        before the feature shipped (proto 0) crashes on them — its old JS feeds
        the mint payload into the completion path. Never send such tabs mint
        jobs; they still serve completions fine."""
        return self.proto >= 2

    @property
    def busy(self) -> int:
        return len(self._jobs)

    @property
    def alive(self) -> bool:
        """Whether the tab has proved recently that it can still run JS.

        A busy worker is trusted regardless: it's mid-stream, and its chunks are
        themselves proof of life (a long thinking pause between chunks must not
        get it evicted)."""
        return self.busy > 0 or (time.monotonic() - self.last_seen) < STALE_AFTER

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    async def send(self, obj: dict) -> None:
        async with self._send_lock:
            await self.ws.send_text(json.dumps(obj))

    def on_frame(self, msg: dict) -> None:
        """Route a worker→server frame to its job queue (called by the WS loop)."""
        self.touch()  # ANY frame proves the tab is still executing
        job = self._jobs.get(msg.get("id"))
        if job is not None:
            job.queue.put_nowait(msg)

    def fail_all(self, reason: str) -> None:
        """On disconnect, unblock every in-flight dispatch."""
        for job in list(self._jobs.values()):
            job.queue.put_nowait({"type": "error", "kind": "upstream",
                                  "detail": reason, "code": 503})

    async def run_mint(self, timeout: float = 45.0) -> str:
        """Ask this tab to mint one captcha param (Aliyun TRACELESS, in-page).

        A mint-only job: the tab runs ``GLM.mintCaptchaSerialized()`` from its
        REAL browser profile — the only mint source Aliyun's traceless scoring
        reliably accepts (synthetic/headless pages get F001'd). The param is
        consumed by a server-side completion on ANY egress (relay or direct):
        the scene is not IP-locked (verified live — minted on a home IP,
        accepted through a Vercel relay egress)."""
        jid = uuid.uuid4().hex
        job = _Job()
        self._jobs[jid] = job
        try:
            await self.send({"type": "job", "id": jid, "payload": {"mint": True}})
            msg = await asyncio.wait_for(job.queue.get(), timeout)
            if msg.get("type") == "captcha" and msg.get("param"):
                self.served += 1  # mint count the /minter page + dashboard show
                return str(msg["param"])
            if msg.get("type") == "error":
                self.failed += 1
                raise UpstreamError(msg.get("detail") or "tab captcha mint failed",
                                    code=msg.get("code") or 502)
            self.failed += 1
            raise UpstreamError(f"unexpected mint frame: {msg.get('type')}", code=502)
        except asyncio.TimeoutError:
            self.failed += 1
            raise UpstreamError("tab captcha mint timeout", code=504)
        finally:
            self._jobs.pop(jid, None)

    async def run_job(self, payload: dict, timeout: float = 180.0) -> AsyncIterator[dict]:
        jid = uuid.uuid4().hex
        job = _Job()
        self._jobs[jid] = job
        yielded = False
        ok = False
        try:
            try:
                await self.send({"type": "job", "id": jid, "payload": payload})
            except Exception as e:  # noqa: BLE001 — ws already gone
                raise UpstreamError(f"worker send failed: {e}", code=503)
            while True:
                try:
                    msg = await asyncio.wait_for(job.queue.get(), timeout)
                except asyncio.TimeoutError:
                    if yielded:
                        # A tab that stopped mid-stream leaves a HALF answer.
                        # Reporting a clean end would make it look complete.
                        raise TruncatedStream(
                            "browser worker stopped responding mid-answer",
                            code=504, partial=True)
                    raise UpstreamError("worker job timeout", code=504)
                t = msg.get("type")
                if t == "chunk":
                    data = msg.get("data")
                    if isinstance(data, dict):
                        yielded = True
                        yield data
                elif t == "done":
                    ok = True
                    return
                elif t == "error":
                    if yielded:
                        # Same reasoning as the timeout: don't dress a cut-off
                        # answer up as a finished one.
                        raise TruncatedStream(msg.get("detail") or "worker error",
                                              code=msg.get("code") or 502, partial=True)
                    raise _map_error(msg)
                # unknown frame types are ignored
        finally:
            self._jobs.pop(jid, None)
            # Count only jobs that actually completed. Incrementing unconditionally
            # (in this finally) made the tab show "served" for captcha rejections,
            # rotations and timeouts — i.e. requests the user never got an answer to.
            if ok:
                self.served += 1
            else:
                self.failed += 1


class WorkerHub:
    def __init__(self) -> None:
        self._workers: list[Worker] = []
        self._rr = 0

    def register(self, ws: Any, agent: str = "") -> Worker:
        w = Worker(ws, agent=agent)
        self._workers.append(w)
        events.emit("worker_connect", worker=w.key, agent=(agent or "")[:70])
        return w

    def unregister(self, w: Worker) -> None:
        try:
            self._workers.remove(w)
        except ValueError:
            pass
        w.fail_all("worker disconnected")
        events.emit("worker_disconnect", worker=w.key)

    def has_worker(self) -> bool:
        """Whether a LIVE worker exists.

        Deliberately excludes frozen tabs: the server uses this to decide between
        browser egress and its own. A backgrounded tab that still holds its socket
        but can't run JS would otherwise swallow every request until each one hit
        the 180s job timeout. Better to fall back to server egress immediately."""
        return any(w.alive for w in self._workers)

    def has_minter(self) -> bool:
        """Whether a live, mint-capable tab exists (page proto >= 2)."""
        return any(w.alive and w.supports_mint for w in self._workers)

    def live_workers(self) -> list[Worker]:
        """All executing (non-frozen) workers — the egress-pool candidates."""
        return [w for w in self._workers if w.alive]

    def pick_minter(self) -> Worker | None:
        """A live tab whose page code understands mint jobs (see
        ``Worker.supports_mint``) — least-busy, round-robin tie-broken."""
        live = [w for w in self.live_workers() if w.supports_mint]
        if not live:
            return None
        self._rr = (self._rr + 1) % len(live)
        rotated = live[self._rr:] + live[:self._rr]
        return min(rotated, key=lambda w: w.busy)

    def pick(self) -> Worker | None:
        """Least-busy LIVE worker, with round-robin tie-breaking across calls."""
        live = self.live_workers()
        if not live:
            return None
        self._rr = (self._rr + 1) % len(live)
        rotated = live[self._rr:] + live[:self._rr]
        return min(rotated, key=lambda w: w.busy)

    def summary(self) -> dict:
        return {
            "connected": len(self._workers),
            "live": sum(1 for w in self._workers if w.alive),
            "served": sum(w.served for w in self._workers),
            "failed": sum(w.failed for w in self._workers),
            "busy": sum(w.busy for w in self._workers),
        }

    async def dispatch(
        self, *, token: str, model: str, messages: list,
        enable_thinking: bool, reasoning_effort: str | None, params: dict | None,
        web_search: bool = False, mcp_servers: list[str] | None = None,
    ) -> AsyncIterator[dict]:
        """Run one upstream job on a connected worker; yield raw upstream ``data``
        dicts. Raises like ``ZaiClient.stream_completion`` (before first yield)."""
        w = self.pick()
        if w is None:
            raise UpstreamError("no browser worker connected", code=503)
        async for data in self.dispatch_to(
            w, token=token, model=model, messages=messages,
            enable_thinking=enable_thinking, reasoning_effort=reasoning_effort,
            params=params, web_search=web_search, mcp_servers=mcp_servers,
        ):
            yield data

    async def dispatch_to(
        self, w: Worker, *, token: str, model: str, messages: list,
        enable_thinking: bool, reasoning_effort: str | None, params: dict | None,
        web_search: bool = False, mcp_servers: list[str] | None = None,
    ) -> AsyncIterator[dict]:
        """Run one upstream job on a SPECIFIC worker — the egress pool picks the
        tab (its IP is a rotation candidate), so dispatch must not re-pick."""
        events.emit("worker_job", worker=w.key, model=model)
        payload = {
            "token": token, "model": model, "messages": messages,
            "enableThinking": enable_thinking, "reasoningEffort": reasoning_effort,
            "params": params or {}, "webSearch": web_search,
        }
        # Optional: pages before mcpServers support ignore unknown payload keys,
        # so an upgraded server keeps working with stale open tabs.
        if mcp_servers:
            payload["mcpServers"] = list(mcp_servers)
        async for data in w.run_job(payload):
            yield data

    async def mint_captcha(self) -> str:
        """Mint one captcha param on a live tab (see ``Worker.run_mint``).
        Only tabs that advertised mint support are asked — a stale pre-mint
        page would crash on the job."""
        w = self.pick_minter()
        if w is None:
            raise UpstreamError("no mint-capable browser worker connected "
                                "(reload the worker tab after an upgrade)", code=503)
        return await w.run_mint()


worker_hub = WorkerHub()


# --------------------------------------------------------------------------- #
# PUBLIC minters (unauthenticated)
# --------------------------------------------------------------------------- #
# The public /minter page lets ANYONE contribute captcha mints from their
# browser. Security model: a MinterHub has NO dispatch methods at all — the
# only job it can ever hand out is {"mint": true}, whose payload contains no
# account token and no conversation content (the tab mints via Aliyun's SDK
# from its own browser profile). Completion jobs — the ones carrying the
# upstream JWT and the user's messages — exist only on WorkerHub, whose
# registrations are auth-gated. There is no code path that routes a
# completion to a public minter.
class MinterHub:
    """Mint-only worker pool: public tabs that serve captcha mints."""

    # cap on simultaneous public sockets — a stranger cannot exhaust the
    # process by opening thousands of tabs/websockets
    MAX_MINTERS = 50

    def __init__(self) -> None:
        self._workers: list[Worker] = []
        self._rr = 0

    def register(self, ws: Any, agent: str = "") -> Worker | None:
        if len(self._workers) >= self.MAX_MINTERS:
            return None  # caller closes the socket
        w = Worker(ws, agent=agent)
        self._workers.append(w)
        events.emit("minter_connect", worker=w.key, agent=(agent or "")[:70])
        return w

    def unregister(self, w: Worker) -> None:
        try:
            self._workers.remove(w)
        except ValueError:
            pass
        w.fail_all("minter disconnected")
        events.emit("minter_disconnect", worker=w.key)

    def has_minter(self) -> bool:
        return any(w.alive and w.supports_mint for w in self._workers)

    def pick_minter(self) -> Worker | None:
        live = [w for w in self._workers if w.alive and w.supports_mint]
        if not live:
            return None
        self._rr = (self._rr + 1) % len(live)
        rotated = live[self._rr:] + live[:self._rr]
        return min(rotated, key=lambda w: w.busy)

    async def mint_captcha(self) -> str:
        """Mint on the LEAST-RECENTLY-SERVED live minter (round-robin-ish).
        Every successful mint increments the tab's `served`, so the counter
        the /minter page shows comes straight from here."""
        w = self.pick_minter()
        if w is None:
            raise UpstreamError("no public minter connected", code=503)
        return await w.run_mint()

    async def kill_all(self) -> int:
        """Force-disconnect every public minter tab (dashboard Kill button).
        Tabs auto-reconnect from their page JS with backoff, so a kill is
        ALSO a revive: the fresh socket + fresh page state clears wedged
        mint loops (e.g. persistent F011 storms on an over-used tab)."""
        n = 0
        for w in list(self._workers):
            try:
                await w.ws.close()
            except Exception:
                pass
            n += 1
        return n

    def summary(self) -> dict:
        return {
            "connected": len(self._workers),
            "live": sum(1 for w in self._workers if w.alive),
            "mints": sum(w.served for w in self._workers),
            "failed": sum(w.failed for w in self._workers),
            "busy": sum(w.busy for w in self._workers),
        }


minter_hub = MinterHub()
