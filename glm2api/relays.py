"""Unified egress pool: browser-worker tabs, HTTP relays, and the server itself.

chat.z.ai rate-limits by *call frequency per IP* — it doesn't care whether the IP
is residential or datacenter; any egress that fires too many calls in a window
gets blocked, and the block answer is a full HTML page (``<!doctype html>…``)
instead of a JSON error or a 429. So this module pools every egress the service
has and spreads the load:

  * **browser workers** — operator tabs registered over WebSocket, each calling
    chat.z.ai from its own IP (see ``worker.py``);
  * **relays** — reverse-proxy workers (the same Cloudflare / Vercel / Railway
    deployments the Gemini/vertex service uses). All three speak the identical
    ``GET  {relay}/proxy?url=<encoded-target>`` interface with optional
    ``PROXY_KEY`` auth, so one list drives every platform;
  * **direct** — the server's own connection (through the outbound forward-proxy
    pool when that is enabled);
  * **tor** — SOCKS-isolated circuits of a local Tor daemon. A distinct
    username:password on Tor's SOCKS port gets its OWN circuit (own exit IP),
    so N credentials behave like N rotating proxies; the exit also changes
    whenever Tor rebuilds the circuit. Enabled/sized from the dashboard.

Every candidate is round-robined **equally** — nothing is prioritised. When a
call comes back as an HTML block page, the egress that made it is cooled down
for a full day (persisted in the DB ``settings`` table, so restarts don't forget)
and skipped while alternatives exist. If *everything* is cooling down, requests
still go out on rotation rather than failing outright.

Relay lines (dashboard textarea) are one URL per line; append ``?key=SECRET`` if
the relay has ``PROXY_KEY`` set — the key is stripped from the URL and sent as an
``X-Proxy-Key`` header instead, matching all three relay deployments.
"""

from __future__ import annotations

import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Optional
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import httpx

from . import db, events

# An egress that drew z.ai's HTML block page stays out of rotation for a day.
COOLDOWN_SECONDS = 24 * 60 * 60


# --------------------------------------------------------------------------- #
# Chrome-impersonating HTTP client for relay requests
# --------------------------------------------------------------------------- #
# Cloudflare's edge fingerprints the TLS ClientHello. Python httpx/aiohttp's
# default hello is a well-known bot signature, and from a datacenter/HF source
# IP Cloudflare silently DROPS the connection (bare ConnectError, no HTTP
# exchange) to *.workers.dev — while the same worker answers a Chrome-shaped
# hello from the very same box (verified: Go tls-client + curl_cffi pass,
# httpx fails). Vercel doesn't fingerprint, which is why it worked anyway.
# So relay requests go out through curl_cffi with Chrome impersonation when
# the package is available; everything else keeps plain httpx.
try:
    from curl_cffi.requests import AsyncSession as _CurlAsyncSession  # type: ignore
except Exception:  # noqa: BLE001 — optional extra; httpx fallback keeps working
    _CurlAsyncSession = None

_curl_session: Any = None


def curl_available() -> bool:
    return _CurlAsyncSession is not None


def chrome_session() -> Any:
    """Process-wide curl_cffi AsyncSession impersonating Chrome (lazy)."""
    global _curl_session
    if _curl_session is None:
        _curl_session = _CurlAsyncSession(impersonate=_CHROME_IMPERSONATION)
    return _curl_session


# chat.z.ai's Aliyun WAF (as of 2026-11) 405-blocks completion POSTs whose TLS
# fingerprint isn't a current Chrome ClientHello: plain httpx (Python TLS) is
# always blocked, and curl_cffi's generic "chrome" (old Chrome 1xx) profile is
# too. Impersonating chrome151 passes consistently (chrome152/142 do not — the
# WAF pins an accepted fingerprint window). Configurable for quick re-pinning
# when z.ai rotates it again.
_CHROME_IMPERSONATION = os.getenv("ZAI_TLS_IMPERSONATE", "chrome151")


_tor_sessions: dict[str, Any] = {}


def tor_session(proxy: str) -> Any:
    """Per-circuit curl_cffi AsyncSession — one SOCKS proxy URL = one Tor exit.

    Kept in a dict so a circuit's TLS session (and Tor circuit) is reused
    across requests instead of being rebuilt every call."""
    s = _tor_sessions.get(proxy)
    if s is None:
        s = _CurlAsyncSession(impersonate=_CHROME_IMPERSONATION, proxy=proxy)
        _tor_sessions[proxy] = s
    return s


def curl_err_to_httpx(e: BaseException) -> httpx.TransportError:
    """Translate a curl_cffi network error into the httpx exception the egress
    loop already knows how to rotate on (connect-phase vs mid-stream)."""
    msg = str(e) or type(e).__name__
    if "connect" in msg.lower() or "resolve" in msg.lower():
        return httpx.ConnectError(msg)
    return httpx.ReadError(msg, request=None)  # type: ignore[call-arg]


class RelayResponse:
    """Facade over a streamed curl_cffi response exposing the small surface the
    SSE consumer uses from httpx responses (status_code / headers / aiter_bytes
    / aread), with curl errors translated so rotation logic sees httpx types."""

    def __init__(self, resp: Any):
        self._r = resp
        self.status_code = resp.status_code
        self.headers = resp.headers

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._r.aiter_content():
                yield chunk
        except Exception as e:  # noqa: BLE001 — translate for the egress loop
            raise curl_err_to_httpx(e) from e

    async def aread(self) -> bytes:
        buf = b""
        async for chunk in self.aiter_bytes():
            buf += chunk
        return buf


async def relay_request(
    url: str, *, headers: dict[str, str], data: bytes, timeout: float,
    proxy: str | None = None,
) -> RelayResponse:
    """POST through the Chrome-impersonating session, streamed. ``proxy``
    routes the POST through a Tor circuit's SOCKS URL instead of the raw
    connection. Raises httpx TransportError subclasses on network failure
    (see curl_err_to_httpx)."""
    try:
        session = tor_session(proxy) if proxy else chrome_session()
        resp = await session.post(
            url, headers=headers, data=data, stream=True, timeout=timeout)
    except Exception as e:  # noqa: BLE001 — translate for the egress loop
        raise curl_err_to_httpx(e) from e
    return RelayResponse(resp)


@asynccontextmanager
async def relay_stream(url: str, *, headers: dict[str, str], data: bytes, timeout: float,
                       proxy: str | None = None):
    """``async with`` facade matching httpx's ``client.stream(...)`` shape so
    the SSE consumer stays identical for direct, relayed and Tor requests."""
    resp = await relay_request(url, headers=headers, data=data, timeout=timeout,
                               proxy=proxy)
    try:
        yield resp
    finally:
        try:
            await resp._r.aclose()  # noqa: SLF001 — closing the wrapped response
        except Exception:  # noqa: BLE001 — already gone
            pass


async def relay_get(url: str, headers: dict[str, str], timeout: float = 30.0) -> Any:
    """Non-streaming GET through the Chrome session. Returns the curl_cffi
    Response (status_code / headers / text / json / raise_for_status). Raises
    httpx TransportError subclasses on network failure."""
    try:
        return await chrome_session().get(url, headers=headers, timeout=timeout)
    except Exception as e:  # noqa: BLE001 — translate for the egress loop
        raise curl_err_to_httpx(e) from e


# --------------------------------------------------------------------------- #
# Block-page detection
# --------------------------------------------------------------------------- #
def looks_like_block_page(content_type: str, snippet: str) -> bool:
    """Recognise z.ai's IP-block answer: a big HTML document on any status.

    The completion endpoint normally answers ``text/event-stream`` (or JSON for
    errors), so an HTML content-type — or a body that starts with a doctype/<html>
    tag — is the tell. Checked with a short snippet, never the whole body."""
    ct = (content_type or "").lower()
    if "text/html" in ct:
        return True
    s = (snippet or "").strip().lower()[:300]
    return s.startswith("<!doctype") or s.startswith("<html")


# --------------------------------------------------------------------------- #
# Relay URL helpers
# --------------------------------------------------------------------------- #
def split_relay(line: str) -> tuple[str, Optional[str]]:
    """Split a configured relay line into ``(base_url, proxy_key)``.

    ``https://w.dev/?key=S`` → ``("https://w.dev", "S")``. A trailing slash is
    trimmed so ``/proxy`` joins cleanly; unknown query params are preserved."""
    url = (line or "").strip().rstrip("/")
    key: Optional[str] = None
    if "?" in url:
        base, _, qs = url.partition("?")
        base = base.rstrip("/")
        kept: list[tuple[str, str]] = []
        for k, v in parse_qsl(qs, keep_blank_values=True):
            if k.lower() == "key":
                key = v
            else:
                kept.append((k, v))
        if kept:
            base += "?" + urlencode(kept)
        url = base
    return url, key


def relay_request_url(relay: str, target: str) -> str:
    """Build the query-mode relay URL — the one interface CF, Vercel and Railway
    relays all share (path mode is unreliable on Vercel due to rewrites)."""
    base, _ = split_relay(relay)
    return f"{base}/proxy?url={quote(target, safe='')}"


def relay_auth_headers(relay: str) -> dict[str, str]:
    """Extra request headers a relay needs (X-Proxy-Key when configured)."""
    _, key = split_relay(relay)
    return {"X-Proxy-Key": key} if key else {}


# --------------------------------------------------------------------------- #
# Pool
# --------------------------------------------------------------------------- #
@dataclass
class Egress:
    """One routable egress candidate."""
    key: str                    # cooldown key: "direct" | "relay:<url>" | "worker:<ip|id>" | "tor:<n>" | "tor-relay:<url>"
    kind: str                   # direct | relay | worker | tor
    url: str = ""               # relay base URL ("" for worker/direct)
    worker: Any = field(default=None, repr=False, compare=False)


class EgressPool:
    """Round-robin over every available egress, with 1-day block cooldowns.

    Relay list + enabled flag persist in the DB ``settings`` table (dashboard
    editable); cooldowns persist there too so a restart doesn't clear them."""
    _CD_KEY = "egress_cooldowns"

    def __init__(self) -> None:
        self._rr = 0

    # ---- relay config (DB) ----
    def raw(self) -> str:
        return db.get_setting("relays", "") or ""

    def enabled(self) -> bool:
        return db.get_setting("relays_enabled", "0") == "1"

    def relays(self) -> list[str]:
        return [ln.strip() for ln in self.raw().splitlines()
                if ln.strip() and not ln.strip().startswith("#")]

    def save(self, text: str, enabled: Optional[bool] = None) -> None:
        db.set_setting("relays", (text or "").strip())
        if enabled is not None:
            db.set_setting("relays_enabled", "1" if enabled else "0")

    def set_enabled(self, on: bool) -> None:
        db.set_setting("relays_enabled", "1" if on else "0")

    # ---- tor config (DB) ----
    def tor_enabled(self) -> bool:
        return db.get_setting("tor_enabled", "0") == "1"

    def tor_socks(self) -> tuple[str, int]:
        host = (db.get_setting("tor_host", "") or "127.0.0.1").strip() or "127.0.0.1"
        try:
            port = int(db.get_setting("tor_port", "") or 9050)
        except (TypeError, ValueError):
            port = 9050
        return host, port

    def tor_circuit_count(self) -> int:
        try:
            return max(1, min(64, int(db.get_setting("tor_circuits", "") or 4)))
        except (TypeError, ValueError):
            return 4

    def tor_proxies(self) -> list[tuple[str, str]]:
        """``(key, socks_url)`` per isolated circuit. A distinct
        username:password pair on Tor's SOCKS port gets its OWN circuit —
        i.e. its own exit IP — so N credentials behave like N proxies."""
        host, port = self.tor_socks()
        return [(f"tor:{i}", f"socks5h://c{i}:x@{host}:{port}")
                for i in range(1, self.tor_circuit_count() + 1)]

    def save_tor(self, *, enabled: bool, host: str, port: Any, circuits: Any) -> None:
        db.set_setting("tor_enabled", "1" if enabled else "0")
        db.set_setting("tor_host", (host or "127.0.0.1").strip() or "127.0.0.1")
        try:
            db.set_setting("tor_port", str(max(1, min(65535, int(port or 9050)))))
        except (TypeError, ValueError):
            db.set_setting("tor_port", "9050")
        try:
            db.set_setting("tor_circuits", str(max(1, min(64, int(circuits or 4)))))
        except (TypeError, ValueError):
            db.set_setting("tor_circuits", "4")

    # ---- tor-relay config (DB) — external tor-relay deployments -------------
    # Standalone tor-relay repo deployed on Render / PandaStack (platforms
    # whose policies allow Tor). They speak the SAME /proxy?url= interface
    # as normal relays, so they ride the relay request path (kind "relay");
    # only the "tor-relay:" key prefix tells them apart in cooldowns/stats.
    def tor_relays_raw(self) -> str:
        return db.get_setting("tor_relays", "") or ""

    def tor_relays_enabled(self) -> bool:
        return db.get_setting("tor_relays_enabled", "0") == "1"

    def tor_relays(self) -> list[str]:
        return [ln.strip() for ln in self.tor_relays_raw().splitlines()
                if ln.strip() and not ln.strip().startswith("#")]

    def save_tor_relays(self, text: str, enabled: Optional[bool] = None) -> None:
        db.set_setting("tor_relays", (text or "").strip())
        if enabled is not None:
            db.set_setting("tor_relays_enabled", "1" if enabled else "0")

    def tor_lock(self) -> bool:
        """When ON, the egress lap uses ONLY tor relays — the operator pins
        all traffic to Tor exits deliberately (account errors, IP blocks and
        cold relays can't leak traffic to the server's own IP)."""
        return db.get_setting("tor_lock", "0") == "1"

    def set_tor_lock(self, on: bool) -> None:
        db.set_setting("tor_lock", "1" if on else "0")

    # ---- tor-relay behaviour knobs (dashboard Tor relays card) ----
    def tor_settings(self) -> dict:
        return {
            "max_retries": max(0, int(db.get_setting("tor_max_retries", "2") or 0)),
            "no_cooldown": db.get_setting("tor_no_cooldown", "1") == "1",
        }

    def save_tor_settings(self, max_retries: Optional[int] = None,
                          no_cooldown: Optional[bool] = None) -> None:
        if max_retries is not None:
            db.set_setting("tor_max_retries", str(max(0, min(10, int(max_retries)))))
        if no_cooldown is not None:
            db.set_setting("tor_no_cooldown", "1" if no_cooldown else "0")

    # ---- cooldowns (DB-backed JSON: key -> unix ts when it ends) ----
    def _cooldowns(self) -> dict[str, float]:
        try:
            raw = json.loads(db.get_setting(self._CD_KEY, "") or "{}")
        except (ValueError, TypeError):
            raw = {}
        now = time.time()
        live = {k: v for k, v in raw.items() if isinstance(v, (int, float)) and v > now}
        if len(live) != len(raw):  # prune expired so the row stays small
            db.set_setting(self._CD_KEY, json.dumps(live))
        return live

    def cooldown(self, key: str, seconds: float | None = None) -> None:
        # no_cooldown (dashboard toggle, default ON) is ABSOLUTE for tor
        # relays: nothing ever sticks — not IP-block benches, not transport
        # cooldowns, not dead-deployment exiles. Every request rides a fresh
        # circuit/exit IP, so no past failure predicts the next request, and
        # the operator chose availability over caution. Only no_cooldown=OFF
        # restores cooldown behaviour (gentle 10min IP-block bench; explicit
        # seconds for dead deployments still always stick).
        tor = key.startswith("tor-relay:")
        if tor:
            try:
                if self.tor_settings()["no_cooldown"]:
                    return  # absolute: NO cooldown whatsoever
            except Exception:
                return
        if seconds is None:
            seconds = COOLDOWN_SECONDS
            if key.startswith("relay:") or tor:
                seconds = 600
        events.emit("cooldown", egress=key, seconds=int(seconds))
        cds = self._cooldowns()
        cds[key] = time.time() + seconds
        db.set_setting(self._CD_KEY, json.dumps(cds))

    def cooldown_left(self, key: str) -> float:
        left = self._cooldowns().get(key, 0.0) - time.time()
        return max(0.0, left)

    def clear_cooldowns(self) -> None:
        db.set_setting(self._CD_KEY, "{}")

    # ---- candidate pool ----
    def candidates(self) -> list[Egress]:
        """Every routable egress right now: live browser workers, enabled
        relays, then the server's own connection (always last-resort material)."""
        from .worker import worker_hub  # late import: worker -> zai_client -> here
        out: list[Egress] = []
        for w in worker_hub.live_workers():
            out.append(Egress(w.key, "worker", worker=w))
        if self.enabled():
            paused = self._paused_relays()
            for r in self.relays():
                if r.rstrip("/") not in paused:
                    out.append(Egress(f"relay:{r}", "relay", url=r))
        if self.tor_enabled():
            for key, proxy in self.tor_proxies():
                out.append(Egress(key, "tor", url=proxy))
        if self.tor_relays_enabled():
            for r in self.tor_relays():
                out.append(Egress(f"tor-relay:{r}", "relay", url=r))
        out.append(Egress("direct", "direct"))
        return out

    def lap(self) -> list[Egress]:
        """Round-robin-ordered candidates for one request, skipping cooled-down
        egresses. If every candidate is cooling down, they are all returned
        anyway — a request must still go out somewhere.

        Tor-lock overrides everything: only tor relays are returned (still
        rotation-ordered among themselves), regardless of what else lives in
        the pool."""
        if self.tor_lock():
            trs = [e for e in self.candidates() if e.key.startswith("tor-relay:")]
            if trs:
                self._rr = (self._rr + 1) % len(trs)
                ordered = trs[self._rr:] + trs[:self._rr]
                free = [e for e in ordered if self.cooldown_left(e.key) <= 0]
                return free or ordered
        cs = self.candidates()
        if not cs:
            return []
        self._rr = (self._rr + 1) % len(cs)
        ordered = cs[self._rr:] + cs[:self._rr]
        free = [e for e in ordered if self.cooldown_left(e.key) <= 0]
        return free or ordered

    def _paused_relays(self) -> set:
        try:
            from . import db
            raw = db.get_setting("paused_relays", "") or ""
            paused = set()
            for part in raw.split(","):
                for line in part.splitlines():
                    line = line.strip().rstrip("/")
                    if line:
                        paused.add(line)
            return paused
        except Exception:
            return set()

    def pause_relay(self, url: str) -> None:
        paused = self._paused_relays()
        paused.add(url.rstrip("/"))
        from . import db
        db.set_setting("paused_relays", chr(10).join(sorted(paused)))

    def resume_relay(self, url: str) -> None:
        paused = self._paused_relays()
        paused.discard(url.rstrip("/"))
        from . import db
        db.set_setting("paused_relays", chr(10).join(sorted(paused)))

    def aux_relays(self) -> list[str]:
        """Relays for aux GETs (guest-token mint, model list) — cooldown-filtered,
        round-robin ordered. Browser workers can't run these (they need the full
        job protocol), so it's relays-then-direct. Tor relays are included
        (their /proxy speaks the same interface) so a tor-locked deployment
        can still fetch the live model list."""
        relays = self.relays() if self.enabled() else []
        if self.tor_relays_enabled():
            relays = relays + self.tor_relays()
        if not relays:
            return []
        free = [r for r in relays
                if self.cooldown_left(self._aux_key(r)) <= 0]
        if not free:
            free = relays
        self._rr = (self._rr + 1) % len(free)
        return free[self._rr:] + free[:self._rr]

    def _aux_key(self, relay: str) -> str:
        """Cooldown key for a relay line as used in the aux rotation."""
        return f"tor-relay:{relay}" if relay in self.tor_relays() else f"relay:{relay}"

    # ---- dashboard ----
    def summary(self) -> dict[str, Any]:
        cds = {k: round(v - time.time()) for k, v in self._cooldowns().items() if v > time.time()}
        cands: list[dict[str, Any]] = []
        for e in self.candidates():
            label = {"direct": "server (own connection)",
                     "relay": urlsplit(e.url).netloc or e.url}.get(e.kind, "")
            if e.kind == "tor":
                label = f"tor circuit {e.key.split(':', 1)[-1]}"
            if e.key.startswith("tor-relay:"):
                label = "tor-relay " + (urlsplit(e.url).netloc or e.url)
            entry: dict[str, Any] = {"key": e.key, "kind": e.kind, "label": label,
                                     "tor": e.key.startswith("tor-relay:"),
                                     "cooldown": round(self.cooldown_left(e.key))}
            if e.kind == "worker" and e.worker is not None:
                w = e.worker
                entry.update({"label": f"worker {w.id}" + (f" · {w.ip}" if w.ip else ""),
                              "served": w.served, "failed": w.failed, "busy": w.busy})
            cands.append(entry)
        return {"enabled": self.enabled(), "count": len(self.relays()),
                "tor_lock": self.tor_lock(),
                "raw": self.raw(), "cooldowns": cds, "candidates": cands}


egress_pool = EgressPool()
