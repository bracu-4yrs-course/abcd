"""FeilinFactoryProvider — captcha params from the FeiLin value factory.

Architecture (proven 15/15 + 3/3 at age 136 min, FACTORY_PLAYBOOK.md):
  one Playwright harvest per ~FEILIN_SESSION_TTL_MIN minutes = the trust
  anchor (browser-issued deviceId + sessionKey); every mint after that is
  browserless (curl_cffi chrome TLS, ~3 s) and produces a 280-char
  captcha_verify_param.  Values do not expire, so a daemon keeper keeps a
  small queue hot and mints on demand.

Fallback: if the factory cannot serve within FEILIN_MINT_WAIT seconds
(no Playwright, harvest failing, upstream down), the inner provider
(browser worker / mint relay) serves — the proxy never starves.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections import deque
from typing import Optional

from .config import settings
from . import events

log = logging.getLogger("glm2api.feilin")

_SESSION_TTL = float(os.getenv("FEILIN_SESSION_TTL_MIN", "100")) * 60.0
# Aliyun's traceless scoring degrades a device session after heavy mint
# volume: params still MINT fine (T001) but fail VERIFICATION at completion
# time (live: 728 mints / 194 mint-fails on one 70-min session while clients
# saw frequent captcha rejections). Rotate proactively by mint count.
_SESSION_MAX_MINTS = int(os.getenv("FEILIN_SESSION_MAX_MINTS", "60"))
# Queue values older than this are discarded on pop — if params CAN go stale,
# a stale one should never be the first captcha a request tries.
_QUEUE_MAX_AGE = float(os.getenv("FEILIN_QUEUE_MAX_AGE_SEC", "600"))
_QUEUE_SIZE = int(os.getenv("FEILIN_QUEUE_SIZE", "4"))
_MINT_WAIT = float(os.getenv("FEILIN_MINT_WAIT", "25"))
# Headed is the ONLY proven mode: headless-born deviceIds are detected by the
# risk engine (F001 on every browserless mint, verified live). Default headed;
# on displayless Linux run under xvfb-run. If launch fails, the keeper backs
# off and the inner browser-worker fallback serves.
_HEADLESS = os.getenv("FEILIN_HEADLESS", "").lower() in ("1", "true", "yes")


# ---- runtime factory controls (dashboard → Settings → Factory Control) ------
# Modes: "on" = harvest + mint normally; "no_harvest" = keep serving whatever
# the queue + live device session still produce, but start NO new Playwright
# harvests (an F001 storm sets a retry-after hold instead); "off" = the factory
# serves nothing at all — every mint falls through to the inner chain.
# Persisted as db settings so a redeploy keeps the operator's choice; read on
# every keeper tick so changes apply within ~2s without a restart.
def _ctl_get() -> dict:
    try:
        from . import db
        mode = (db.get_setting("factory_mode", "on") or "on").strip().lower()
        if mode not in ("on", "no_harvest", "off"):
            mode = "on"
        try:
            delay = float(db.get_setting("factory_harvest_delay", "120") or 120)
        except Exception:
            delay = 120.0
        return {"mode": mode, "harvest_delay": max(0.0, delay)}
    except Exception:
        return {"mode": "on", "harvest_delay": 120.0}


def _ctl_set(mode: str | None = None, harvest_delay: float | None = None,
             burst: int | None = None) -> dict:
    try:
        from . import db
        if mode is not None:
            m = (mode or "").strip().lower()
            if m not in ("on", "no_harvest", "off"):
                m = "on"
            db.set_setting("factory_mode", m)
        if harvest_delay is not None:
            db.set_setting("factory_harvest_delay", str(max(0.0, float(harvest_delay))))
        if burst is not None:
            db.set_setting("factory_burst", str(max(0, min(60, int(burst)))))
    except Exception:
        pass
    return _ctl_get()


def _ctl_burst() -> int:
    """Burst meter: extra queue capacity ON TOP of the base target during
    peak load (the drain-pressure valve already scales with demand; burst
    lifts the CEILING so a peak can bank more values ahead of time)."""
    try:
        from . import db
        return max(0, min(60, int(db.get_setting("factory_burst", "0") or 0)))
    except Exception:
        return 0


def _harvest_hold_left() -> int:
    """Seconds until a failed-harvest retry hold expires (0 = no hold)."""
    try:
        from . import db
        raw = db.get_setting("factory_harvest_hold", "")
        if raw:
            left = float(raw) - time.time()
            if left > 0:
                return int(left)
            db.set_setting("factory_harvest_hold", "")
    except Exception:
        pass
    return 0


def _set_harvest_hold(seconds: float) -> None:
    """Hold harvests until now+seconds (set after a failure)."""
    try:
        from . import db
        db.set_setting("factory_harvest_hold",
                       str(time.time() + max(0.0, float(seconds))))
    except Exception:
        pass


def _harvest_tor_flag() -> bool:
    try:
        from . import db
        return (db.get_setting("factory_harvest_tor", "0") or "0") == "1"
    except Exception:
        return False


def _harvest_proxy() -> Optional[dict]:
    """Playwright proxy dict for the harvest browser, or None (direct).

    Operator toggle "harvest via tor": borrows one isolated circuit from the
    tor pool (relays.tor_proxies). A fresh egress IP per harvest shakes
    Aliyun's per-IP mint scoring. Playwright wants username/password as
    separate fields — the circuit selector goes there (each c<i>:x pair is
    its own tor circuit = its own exit IP)."""
    try:
        from . import db
        if (db.get_setting("factory_harvest_tor", "0") or "0") != "1":
            return None
        from .relays import egress_pool
        circuits = egress_pool.tor_proxies()
        if not circuits:
            return None
        # round-robin by harvest count so consecutive harvests land on
        # different exits
        n = int(db.get_setting("factory_harvests_total", "0") or 0)
        db.set_setting("factory_harvests_total", str(n + 1))
        key, url = circuits[n % len(circuits)]
        # "socks5h://c1:x@127.0.0.1:9050" -> server + separate credentials
        try:
            from urllib.parse import urlsplit
            u = urlsplit(url)
            return {"server": f"socks5://{u.hostname}:{u.port}",
                    "username": u.username or "",
                    "password": u.password or ""}
        except Exception:
            return None
    except Exception:
        return None


class FeilinFactoryProvider:
    """CaptchaProvider implementation backed by mint_factory.ValueFactory."""

    def __init__(self, inner):
        self._inner = inner
        self._queue: deque = deque()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._dev = None            # mint_factory.DeviceSession
        self._dev_born = 0.0        # monotonic time of harvest
        self._mint_fail = 0         # consecutive mint failures for current dev
        self._mint_lock = threading.Lock()  # guards the shared curl_cffi session
        self._session_mints = 0     # mints served by the current device session
        self._drains = 0            # queue pops in the current pressure window
        self._drain_ts = 0.0        # when the window opened
        self.stats = {"harvests": 0, "harvest_fails": 0, "mints": 0,
                      "mint_fails": 0, "fallbacks": 0, "expired": 0}
        self._last_diag = {}

    # -- provider protocol ---------------------------------------------------

    async def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._keeper, name="feilin-keeper",
                                            daemon=True)
            self._thread.start()
        res = self._inner.start()
        if asyncio.iscoroutine(res):
            await res

    def pop_queued(self) -> Optional[str]:
        """Instant queue pop (no waiting) — used by the pooled dispatcher so a
        dry factory doesn't block the mint-relay peer. None = queue empty.
        Values older than _QUEUE_MAX_AGE are discarded, never served.
        Factory OFF mode: serves nothing, instantly (caller falls to peers)."""
        if _ctl_get()["mode"] == "off":
            return None
        with self._lock:
            while self._queue:
                v, born = self._queue.popleft()
                if time.monotonic() - born <= _QUEUE_MAX_AGE:
                    self._bump_drain()
                    events.emit("captcha_used", source="factory-queue",
                                queue=len(self._queue))
                    return v
                self.stats["expired"] += 1
                events.emit("mint", ok=False, msg="queued value expired -> discarded")
        return None

    def _bump_drain(self) -> None:
        """Record one queue drain. Drains inside a 5-minute window raise the
        keeper's fill target (pressure valve): bursts make the factory mint
        harder; idle time decays the target back to the base size."""
        now = time.monotonic()
        if now - self._drain_ts > 300.0:
            self._drains = 0
            self._drain_ts = now
        self._drains += 1

    def _target(self) -> int:
        if time.monotonic() - self._drain_ts > 300.0:
            self._drains = 0
        # Burst meter lifts the CEILING: base + pressure + operator burst.
        return min(_QUEUE_SIZE + self._drains + _ctl_burst(), 40)

    def _direct_mint_sync(self) -> Optional[str]:
        """Blocking browserless mint on the shared session (thread-safe via
        _mint_lock; call through asyncio.to_thread from async contexts)."""
        import mint_feilin as M
        from mint_factory import mint_value
        with self._lock:
            dev = self._dev
        if dev is None:
            return None
        with self._mint_lock:
            try:
                diag = {}
                v = mint_value(self._http, M, dev, diag=diag)
                self._last_diag = diag
                if v:
                    self.stats["mints"] += 1
                    events.emit("captcha_used", source="factory-direct",
                                code=diag.get("code"), ip=str(diag.get("ip") or "")[:24])
                return v
            except Exception as e:
                log.warning("feilin direct mint error: %s", e)
                return None

    async def mint(self) -> Optional[str]:
        if _ctl_get()["mode"] == "off":
            # Factory OFF: straight to the inner provider, no wait.
            self.stats["fallbacks"] += 1
            events.emit("mint", ok=False, msg="factory off -> fallback")
            res = self._inner.mint()
            return await res if asyncio.iscoroutine(res) else res
        deadline = time.monotonic() + _MINT_WAIT
        while time.monotonic() < deadline:
            v = self.pop_queued()
            if v:
                return v
            # Pressure valve: queue dry but session alive -> mint one NOW
            # (~3s browserless) instead of idling until the keeper refills.
            with self._lock:
                dev = self._dev
            if dev is not None:
                v = await asyncio.to_thread(self._direct_mint_sync)
                if v:
                    self._bump_drain()
                    return v
            await asyncio.sleep(0.5)
        # factory couldn't serve in time — fall through to the old path
        self.stats["fallbacks"] += 1
        events.emit("mint", ok=False, msg="factory slow/empty -> fallback")
        log.warning("feilin factory slow/empty -> falling back to %s",
                    type(self._inner).__name__)
        res = self._inner.mint()
        return await res if asyncio.iscoroutine(res) else res

    async def aclose(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10.0)
        res = self._inner.aclose()
        if asyncio.iscoroutine(res):
            await res

    def status(self) -> dict:
        with self._lock:
            q = len(self._queue)
        ctl = _ctl_get()
        hold = _harvest_hold_left()
        return {"queue": q, "queue_target": self._target(),
                "session_age_min": round((time.monotonic() - self._dev_born) / 60.0, 1)
                if self._dev else None,
                "session_mints": self._session_mints,
                "headless": _HEADLESS, "ttl_min": _SESSION_TTL / 60.0,
                "last_mint": self._last_diag, **self.stats,
                "mode": ctl["mode"], "harvest_delay": ctl["harvest_delay"],
                "burst": _ctl_burst(),
                "harvest_hold_left": hold if hold > 0 else None,
                "harvest_tor": _harvest_tor_flag()}

    async def mint_direct(self) -> Optional[str]:
        """Mint a fresh value directly, bypassing the queue.  Used for captcha
        retries — the queued value may be stale (certifyId expired), so each
        retry mints fresh (~3s) instead of popping another stale one."""
        with self._lock:
            dev = self._dev
        if dev is None:
            return await self.mint()
        return await asyncio.to_thread(self._direct_mint_sync)

    # -- keeper thread -------------------------------------------------------

    def _keeper(self):
        while not self._stop.is_set():
            try:
                mode = _ctl_get()["mode"]
                if mode == "off":
                    # Factory OFF: keeper idles — no harvest, no minting. The
                    # queue is already sealed by pop_queued/mint gating.
                    self._stop.wait(5.0)
                    continue
                self._ensure_session()
                self._fill_queue()
            except Exception as e:
                log.warning("feilin keeper error: %s", e)
                with self._lock:
                    self._dev = None
            self._stop.wait(2.0)

    def _ensure_session(self):
        if self._dev is not None and (time.monotonic() - self._dev_born) < _SESSION_TTL:
            return
        ctl = _ctl_get()
        if ctl["mode"] == "no_harvest":
            # Operator paused harvesting: keep the last session minting if it
            # still works, but never open a new Playwright harvest.
            return
        hold = _harvest_hold_left()
        if hold > 0:
            events.emit("harvest", ok=False, msg=f"retry hold: {hold}s left")
            return
        with self._lock:
            self._dev = None
        proxy = _harvest_proxy()
        log.info("feilin: harvesting device session (headless=%s, tor=%s)...",
                 _HEADLESS, bool(proxy))
        started = time.monotonic()
        dev = self._harvest(proxy)
        if dev is None:
            self.stats["harvest_fails"] += 1
            events.emit("harvest", ok=False, seconds=round(time.monotonic() - started, 1))
            log.warning("feilin: harvest failed (%.0fs)", time.monotonic() - started)
            # F001/failed harvest -> hold for the operator's delay before the
            # next attempt (no rapid-fire harvest loop when Aliyun is upset).
            _set_harvest_hold(ctl["harvest_delay"])
            self._stop.wait(min(15.0, ctl["harvest_delay"]))
            return
        with self._lock:
            self._dev = dev
            self._dev_born = time.monotonic()
            self._mint_fail = 0
            self._session_mints = 0
        self.stats["harvests"] += 1
        events.emit("harvest", ok=True, seconds=round(time.monotonic() - started, 1),
                    device=dev.parts[1][:18])
        log.info("feilin: session ready in %.0fs (deviceId %s...)",
                 time.monotonic() - started, dev.parts[1][:40])

    @staticmethod
    def _harvest(proxy: str | None = None):
        import asyncio as _aio

        from mint_factory import harvest_device_session
        try:
            return _aio.run(harvest_device_session(headless=_HEADLESS, proxy=proxy))
        except Exception as e:
            log.warning("feilin harvest exception: %s", e)
            return None

    def _fill_queue(self):
        import time as _t

        import mint_feilin as M
        from curl_cffi import requests as creq
        from mint_factory import mint_value

        if getattr(self, "_http", None) is None:
            self._http = creq.Session(impersonate="chrome")
        while not self._stop.is_set():
            with self._lock:
                dev = self._dev
                if len(self._queue) >= self._target() or dev is None:
                    return
            try:
                diag = {}
                v = mint_value(self._http, M, dev, diag=diag)
                self._last_diag = diag
            except Exception as e:
                log.warning("feilin mint exception: %s", e)
                v = None
                self._last_diag = {"error": str(e)[:200]}
            if v:
                self.stats["mints"] += 1
                self._session_mints += 1
                self._mint_fail = 0
                events.emit("mint", ok=True, queue=len(self._queue) + 1,
                            ip=(diag.get("ip") or "")[:24], code=diag.get("code"))
                with self._lock:
                    self._queue.append((v, _t.monotonic()))
                # proactive session rotation: heavy mint volume on one device
                # session degrades Aliyun's verification score (mints keep
                # succeeding while completions get rejected)
                if self._session_mints >= _SESSION_MAX_MINTS:
                    log.warning("feilin: %d mints on this session -> rotating proactively",
                                self._session_mints)
                    with self._lock:
                        self._dev = None
                        self._session_mints = 0
                    return
            else:
                self.stats["mint_fails"] += 1
                self._mint_fail += 1
                events.emit("mint", ok=False, code=diag.get("code"),
                            msg=str(diag.get("msg"))[:110])
                if self._mint_fail >= 2:
                    log.warning("feilin: 2 consecutive mint fails -> rotating session")
                    with self._lock:
                        self._dev = None
                    return
            _t.sleep(0.8)
