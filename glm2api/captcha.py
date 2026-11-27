"""Captcha providers.

chat.z.ai requires a fresh, single-use ``captcha_verify_param`` per completion
(Aliyun TRACELESS).  It cannot be forged or replayed server-side, so the real
provider drives a headless browser running Aliyun's SDK (``captcha_worker.py``).
Two fallbacks are included for development:

  * ManualProvider — pops pre-harvested params from a file (one base64 per line).
  * NoneProvider   — omits the param (only works if upstream enable_captcha=off).
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections import deque
from typing import Optional, Protocol

from .config import settings
from . import events


class CaptchaProvider(Protocol):
    async def start(self) -> None: ...
    async def mint(self) -> Optional[str]: ...
    async def aclose(self) -> None: ...


class NoneProvider:
    async def start(self) -> None:
        pass

    async def mint(self) -> Optional[str]:
        return None

    async def aclose(self) -> None:
        pass


class ManualProvider:
    """Reads newline-delimited captcha_verify_param values from a file and hands
    them out one at a time (each is single-use).  Useful for testing the rest of
    the proxy with params harvested from a real browser."""

    def __init__(self, path: str):
        self._path = path
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        pass

    async def mint(self) -> Optional[str]:
        async with self._lock:
            if not os.path.exists(self._path):
                raise RuntimeError(f"captcha manual file not found: {self._path}")
            with open(self._path, encoding="utf-8") as fh:
                lines = [l.strip() for l in fh if l.strip()]
            if not lines:
                raise RuntimeError("no captcha params left in manual file")
            param = lines.pop(0)
            with open(self._path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + ("\n" if lines else ""))
            return param

    async def aclose(self) -> None:
        pass


class BrowserProvider:
    """Wraps captcha_worker.CaptchaWorker. **Lazy**: Chromium launches on the first
    mint() (NOT at app startup) and auto-stops after an idle period, so the browser
    isn't resident when nothing is using it — keeps the HF Space light and avoids a
    boot-time hang. Imported lazily so the proxy also runs without Playwright."""

    def __init__(self, pool_size: int, idle_timeout: float = 180.0):
        self._pool_size = pool_size
        self._idle_timeout = idle_timeout
        self._worker = None
        self._lock = asyncio.Lock()
        self._last_used = 0.0
        self._idle_task = None

    async def start(self) -> None:
        return  # no browser at boot — launched on demand by mint()

    async def _ensure_worker(self):
        if self._worker is not None:
            return self._worker
        async with self._lock:
            if self._worker is None:
                from captcha_worker import CaptchaWorker  # type: ignore
                from .proxies import proxy_manager
                try:
                    worker = CaptchaWorker(proxy=proxy_manager.playwright_proxy())
                except TypeError:
                    worker = CaptchaWorker()
                start = getattr(worker, "start", None)
                if start is not None:
                    res = start()
                    if asyncio.iscoroutine(res):
                        await res
                self._worker = worker
                if self._idle_task is None or self._idle_task.done():
                    self._idle_task = asyncio.create_task(self._idle_reaper())
        return self._worker

    async def mint(self) -> Optional[str]:
        worker = await self._ensure_worker()
        self._last_used = time.monotonic()
        res = worker.mint()
        out = await res if asyncio.iscoroutine(res) else res
        self._last_used = time.monotonic()
        if out:
            events.emit("captcha_used", source="browser-worker")
        return out

    async def _idle_reaper(self) -> None:
        try:
            while self._worker is not None:
                await asyncio.sleep(max(30.0, self._idle_timeout / 2))
                if self._worker is not None and (time.monotonic() - self._last_used) >= self._idle_timeout:
                    await self._stop_worker()
                    return
        except asyncio.CancelledError:
            pass

    async def _stop_worker(self) -> None:
        async with self._lock:
            worker, self._worker = self._worker, None
        if worker is None:
            return
        close = (getattr(worker, "aclose", None) or getattr(worker, "stop", None)
                 or getattr(worker, "close", None))
        if close is not None:
            try:
                res = close()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    async def aclose(self) -> None:
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
        await self._stop_worker()

    async def reset(self) -> None:
        """Stop the warm worker so the next mint() re-launches it (e.g. to pick up a
        newly-configured outbound proxy)."""
        await self._stop_worker()


class QueuedProvider:
    """Pre-mints from the inner provider on a background loop.

    FeiLin finding (FACTORY_PLAYBOOK): captcha values do NOT expire, so a
    small queue turns the inner provider's latency (browser worker ~20-30 s
    per mint, cold relay ~60 s) into zero for callers.  The inner provider's
    ENTIRE lifecycle (start, mints, close) runs on one persistent event loop
    in the pump thread — Playwright objects are loop-bound and must never
    hop loops."""

    def __init__(self, inner: CaptchaProvider, size: int = 2):
        self._inner = inner
        self._size = size
        self._q: deque = deque()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._fails = 0
        self._demand = 0  # 0 = stay cold; >0 = factory failed, boot the inner provider

    async def start(self) -> None:
        # Intentionally NOT starting the inner provider here: the browser
        # worker would boot Chromium at app startup and keep it resident —
        # exactly the RAM/vCPU burn the factory exists to avoid. The pump
        # thread starts, but it idles until mint() actually drains the queue
        # (i.e. the factory is down); only then does the inner provider boot.
        if self._thread is None:
            self._thread = threading.Thread(target=self._pump, name="captcha-queue",
                                            daemon=True)
            self._thread.start()

    def _pump(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._run())
        finally:
            try:
                self._loop.run_until_complete(self._close_inner())
            except Exception:
                pass
            try:
                self._loop.close()
            except Exception:
                pass

    async def _run(self) -> None:
        import logging
        log = logging.getLogger("glm2api.captcha")
        # Lazy wake: an idle pump costs nothing; a demand counter set by
        # mint() (queue empty, factory failed) is what actually boots the
        # inner provider. Started once, it keeps the queue warm thereafter.
        started = False
        while not self._stop.is_set():
            try:
                with self._lock:
                    room = len(self._q) < self._size
                if room and self._demand > 0:
                    if not started:
                        res = self._inner.start()
                        if asyncio.iscoroutine(res):
                            await res
                        started = True
                    v = await self._inner.mint()
                    if v:
                        self._fails = 0
                        with self._lock:
                            self._q.append(v)
                        continue
                    self._fails += 1
            except Exception as e:
                log.warning("queue pump mint error: %s", e)
            # warm: poll fast so the queue refills immediately after demand;
            # cold (demand==0): slow poll costs nothing.
            await asyncio.sleep(1.0 if self._demand > 0 else 15.0)

    async def _close_inner(self) -> None:
        try:
            res = self._inner.aclose()
            if asyncio.iscoroutine(res):
                await res
        except Exception:
            pass

    async def mint(self) -> Optional[str]:
        with self._lock:
            if self._q:
                v = self._q.popleft()
                events.emit("captcha_used", source="queued-fallback",
                            queue=len(self._q))
                return v
            self._demand += 1
        if self._loop is not None:
            return await asyncio.wrap_future(
                asyncio.run_coroutine_threadsafe(self._inner.mint(), self._loop))
        return await self._inner.mint()

    async def aclose(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=20.0)
            self._thread = None

    def status(self) -> dict:
        st = getattr(self._inner, "status", None)
        inner = st() if callable(st) else {"provider": type(self._inner).__name__}
        with self._lock:
            qlen = len(self._q)
        return {"queued": qlen, "queue_target": self._size,
                "warm": self._demand > 0, "inner": inner}


def _db_relays() -> tuple[bool, list[str]]:
    """Dashboard-configured relays (Egress tab -> Captcha mint relays):
    (enabled, urls).  DB wins over env so the site config is authoritative;
    read per-mint so edits apply without restart."""
    try:
        from . import db
        on = (db.get_setting("mint_relays_enabled", "0") or "0") == "1"
        raw = db.get_setting("mint_relays", "") or ""
        urls = [u.strip().rstrip("/") for u in raw.replace(",", chr(10)).splitlines() if u.strip()]
        return on, urls
    except Exception:
        return False, []


class RemoteProvider:
    """Fetch captcha params from mint-relay(s) — HTTP, no local browser.

    The captcha param is just a string placed in the completion body, and
    mint-IP != completion-IP already holds (that's how the CF relays work),
    so minting can live on any browser-capable host.  URL sources, in
    priority order: the dashboard setting (live, no restart) then the
    CAPTCHA_RELAY_URLS env fallback.  A relay that errors gets a 60s
    cooldown and the next one serves — same rotation as the egress pool.
    """

    def __init__(self, urls: list[str]):
        self._env_urls = [u.rstrip("/") for u in urls if u.strip()]
        self._i = 0
        self._cooldown: dict[str, float] = {}
        self._started = False

    def _urls(self) -> list[str]:
        on, urls = _db_relays()
        return urls if (on and urls) else self._env_urls

    async def start(self) -> None:
        self._started = True

    def _pick(self) -> str | None:
        urls = self._urls()
        now = time.monotonic()
        for _ in range(len(urls)):
            u = urls[self._i % len(urls)]
            self._i += 1
            if self._cooldown.get(u, 0.0) <= now:
                return u
        return None  # every relay cooling down

    async def mint(self) -> Optional[str]:
        """Handles both relay protocols:
        sync  — POST /mint returns the param directly (fast, warm relays)
        async — POST /mint returns {id} (202); poll GET /mint/{id} until
                ok/failed.  Needed on platforms whose proxy kills slow
                requests (SnapDeploy free tier) — every poll is a fast GET.
        """
        import asyncio

        import httpx

        url = self._pick()
        if url is None:
            return None
        try:
            async with httpx.AsyncClient(timeout=20.0) as c:
                r = await c.post(url + "/mint")
                j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                if "captcha_verify_param" in j:
                    events.emit("captcha_used", source="mint-relay",
                                relay=str(url).rsplit("//", 1)[-1][:40])
                    return j["captcha_verify_param"]
                job = j.get("id")
                if not job:
                    raise RuntimeError(f"relay {r.status_code}: {str(j)[:120]}")
                # async-job protocol: poll fast GETs up to ~50s
                deadline = time.monotonic() + 50.0
                while time.monotonic() < deadline:
                    await asyncio.sleep(1.5)
                    p = await c.get(url + "/mint/" + job)
                    pj = p.json() if p.headers.get("content-type", "").startswith("application/json") else {}
                    if pj.get("status") == "ok":
                        events.emit("captcha_used", source="mint-relay",
                                    relay=str(url).rsplit("//", 1)[-1][:40])
                        return pj.get("captcha_verify_param")
                    if pj.get("status") == "failed":
                        raise RuntimeError(f"relay mint failed: {str(pj.get('error'))[:150]}")
                raise RuntimeError("relay mint timed out")
        except Exception:
            self._cooldown[url] = time.monotonic() + 60.0
            return None

    async def aclose(self) -> None:
        pass


class DispatchProvider:
    """POOLED dispatcher: the factory and the mint-relay are PEERS in a fair
    rotation, each with its own short failure cooldown — one failing never
    blocks or negates the other; a dry pool just skips to the next peer. The
    browser fallback chain stays as the final tier exactly as before.

    Peer order: factory first (instant queue pop, zero marginal cost), then
    mint-relay. Rotation remembers the LAST peer that served and starts the
    next mint from the peer after it — under sustained load the two share.
    """

    _PEER_CD = 20.0  # one failed peer sits out briefly; the other serves

    def __init__(self, inner: CaptchaProvider):
        self._inner = inner
        self._remote = RemoteProvider([])
        self._remote.start()
        self._rr = 0          # round-robin cursor over live peers
        self._fail_cd: dict[str, float] = {}

    async def start(self) -> None:
        res = self._inner.start()
        if asyncio.iscoroutine(res):
            await res

    def _peers(self) -> list[tuple[str, object]]:
        """(name, mint-coroutine-factory) for every peer that can serve now,
        rotation-ordered starting after the last peer that served.
        Operator peer gates (Captcha Sources panel) exclude a halted peer
        entirely."""
        on, urls = _db_relays()
        peers: list[tuple[str, object]] = []
        pop = getattr(self._inner, "pop_queued", None)
        gates: dict[str, bool] = {}
        try:
            from .server import _pool_peer_gate_state
            gates = dict(_pool_peer_gate_state)
        except Exception:
            pass
        if callable(pop) and not gates.get("factory"):
            peers.append(("factory", pop))  # instant, never blocks
        if on and urls and not gates.get("mint-relay"):
            peers.append(("mint-relay", self._remote))
        if not peers:
            return []
        now = time.monotonic()
        live = [(n, p) for n, p in peers if self._fail_cd.get(n, 0.0) <= now]
        if not live:
            # both cooling — try them anyway rather than starving; a stale
            # cd beats a guaranteed None
            live = peers
        self._rr += 1
        k = self._rr % len(live)
        return live[k:] + live[:k]

    async def mint(self, force_fresh: bool = False) -> Optional[str]:
        # Captcha RETRIES need a FRESH value (queued ones go stale with the
        # certifyId) — the factory's direct path exists exactly for that.
        if force_fresh and hasattr(self._inner, "mint_direct"):
            return await self._inner.mint_direct()
        tried: set[str] = set()
        for _ in range(4):
            peers = self._peers()
            if not peers:
                break
            for name, peer in peers:
                if name in tried:
                    continue
                tried.add(name)
                try:
                    if name == "factory":
                        v = peer()  # pop_queued — instant
                    else:
                        v = await peer.mint()
                    if v:
                        return v
                except Exception:
                    v = None
                if not v:
                    self._fail_cd[name] = time.monotonic() + self._PEER_CD
            # every peer dry — give the keepers a beat to refill, then a
            # second pass over whichever recovered
            await asyncio.sleep(1.0)
        # final tier unchanged: the inner chain's own mint (factory's wait+
        # fallback logic) — covers force_fresh-less deep fallback
        res = self._inner.mint()
        return await res if asyncio.iscoroutine(res) else res

    async def aclose(self) -> None:
        for p in (self._inner, self._remote):
            try:
                res = p.aclose()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass

    def status(self) -> dict:
        st = getattr(self._inner, "status", None)
        return st() if callable(st) else {"provider": type(self._inner).__name__}


def get_provider() -> CaptchaProvider:
    kind = settings.captcha_provider.lower()
    relay_urls = [u for u in (os.getenv("CAPTCHA_RELAY_URLS")
                              or "").split(",") if u.strip()]
    if kind == "none":
        return NoneProvider()
    if kind == "manual":
        return ManualProvider(settings.captcha_manual_file)
    if kind == "factory":
        # FeiLin value factory (browserless mints, one harvest per ~100 min).
        # Fallback chain: dashboard relays (via DispatchProvider) > factory >
        # env relays or the old browser worker.
        from .feilin_provider import FeilinFactoryProvider
        fallback = QueuedProvider(
            RemoteProvider(relay_urls) if relay_urls
            else BrowserProvider(settings.captcha_pool_size), size=2)
        return DispatchProvider(FeilinFactoryProvider(fallback))
    if kind == "remote" or (kind in ("browser", "auto") and relay_urls):
        # "auto": relay URLs set -> engine runs browserless by default; the
        # mint browser AND its egress live on the relay hosts.
        inner = RemoteProvider(relay_urls) if relay_urls else NoneProvider()
        return DispatchProvider(inner)
    return DispatchProvider(BrowserProvider(settings.captcha_pool_size))
