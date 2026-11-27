"""Optional outbound proxy (e.g. Webshare residential) for ALL chat.z.ai egress.

When enabled with ≥1 proxy, every outbound path routes through it:
  * the headless **login browser** (slider-captcha solve),
  * the **captcha-worker browser** (completion-captcha mint),
  * the **httpx API client** (completions, guest-token mint, model list).

So chat.z.ai / Aliyun see the proxy's IP instead of the host's datacenter IP — which is
what lets auto-login + completions work from a flagged HF Space. Disabled or empty =>
direct (normal) behaviour, unchanged.

The proxy list + on/off flag persist in the DB ``settings`` table (survive restarts,
editable from the dashboard). Each line accepts the common Webshare formats:

    host:port:user:pass        # Webshare "Username/Password" list export
    host:port
    http://user:pass@host:port
    socks5://user:pass@host:port
    user:pass@host:port
"""

from __future__ import annotations

import time
from typing import Any, Optional
from urllib.parse import quote

from . import db


def parse_proxy(line: str) -> Optional[dict[str, Any]]:
    """Parse one proxy line into ``{scheme, host, port, username, password}`` or None."""
    line = (line or "").strip()
    if not line or line.startswith("#"):
        return None
    scheme = "http"
    rest = line
    if "://" in line:
        scheme, rest = line.split("://", 1)
        scheme = (scheme or "http").lower()
    host = port = user = pwd = None

    # 1) try user:pass@host:port  (only valid if the part after @ is host:port)
    if "@" in rest:
        cred, hostport = rest.rsplit("@", 1)
        hp = hostport.split(":")
        if len(hp) == 2 and hp[1].isdigit():
            host, port = hp[0], hp[1]
            if ":" in cred:
                user, pwd = cred.split(":", 1)
            else:
                user = cred or None
    # 2) fall back to colon-delimited host:port[:user:pass]  (Webshare list export;
    #    password may contain ':' or '@', so this also rescues a mis-@-split above)
    if host is None:
        parts = rest.split(":")
        if len(parts) >= 4 and parts[1].isdigit():
            host, port, user, pwd = parts[0], parts[1], parts[2], ":".join(parts[3:])
        elif len(parts) >= 2 and parts[1].isdigit():
            host, port = parts[0], parts[1]
    if not host or port is None or not str(port).isdigit():
        return None
    return {"scheme": "socks5" if scheme.startswith("socks") else "http",
            "host": host, "port": int(port), "username": user or None, "password": pwd or None}


def to_httpx_url(p: dict[str, Any]) -> str:
    auth = ""
    if p.get("username"):
        auth = quote(p["username"], safe="")
        if p.get("password"):
            auth += ":" + quote(p["password"], safe="")
        auth += "@"
    return f"{p['scheme']}://{auth}{p['host']}:{p['port']}"


def to_playwright(p: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"server": f"{p['scheme']}://{p['host']}:{p['port']}"}
    if p.get("username"):
        out["username"] = p["username"]
    if p.get("password"):
        out["password"] = p["password"]
    return out


def _mask(p: dict[str, Any]) -> dict[str, Any]:
    u = p.get("username")
    return {"scheme": p["scheme"], "host": p["host"], "port": p["port"],
            "username": (u[:3] + "***") if u else None}


class ProxyManager:
    """DB-backed list of outbound proxies + an enabled flag. Singleton."""

    def __init__(self) -> None:
        self._rr = 0

    # ---- persistence ----
    def raw(self) -> str:
        return db.get_setting("proxies", "") or ""

    def enabled(self) -> bool:
        return db.get_setting("proxy_enabled", "0") == "1"

    def proxies(self) -> list[dict[str, Any]]:
        return [p for ln in self.raw().splitlines() if (p := parse_proxy(ln))]

    def save(self, text: str, enabled: Optional[bool] = None) -> None:
        db.set_setting("proxies", (text or "").strip())
        if enabled is not None:
            db.set_setting("proxy_enabled", "1" if enabled else "0")

    def set_enabled(self, on: bool) -> None:
        db.set_setting("proxy_enabled", "1" if on else "0")

    # ---- selection ----
    def _active(self) -> Optional[list[dict[str, Any]]]:
        if not self.enabled():
            return None
        ps = self.proxies()
        return ps or None

    def current(self) -> Optional[dict[str, Any]]:
        """Round-robin pick among active proxies (used per browser launch)."""
        ps = self._active()
        if not ps:
            return None
        p = ps[self._rr % len(ps)]
        self._rr += 1
        return p

    def playwright_proxy(self) -> Optional[dict[str, Any]]:
        p = self.current()
        return to_playwright(p) if p else None

    def httpx_url(self) -> Optional[str]:
        """Sticky first proxy for the long-lived API client (rebuilt only on change)."""
        ps = self._active()
        return to_httpx_url(ps[0]) if ps else None

    def summary(self) -> dict[str, Any]:
        ps = self.proxies()
        return {"enabled": self.enabled(), "count": len(ps), "raw": self.raw(),
                "proxies": [_mask(p) for p in ps]}


async def test_proxy(p: dict[str, Any]) -> dict[str, Any]:
    """Make a request through ``p`` to an IP-echo service; return egress IP + latency."""
    import httpx

    url = to_httpx_url(p)
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(proxy=url, timeout=20.0) as c:
            r = await c.get("https://api.ipify.org?format=json")
            ip = r.json().get("ip") if r.headers.get("content-type", "").startswith("application/json") else r.text.strip()
        return {"ok": True, "ip": ip, "ms": int((time.monotonic() - t0) * 1000), **_mask(p)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e), **_mask(p)}


proxy_manager = ProxyManager()
