"""Standalone captcha mint-relay — the browser lives HERE, not in the engine.

Deploy this on any browser-capable host (an HF Space, a VPS, your own box)
and point glm2api engines at it with:

    CAPTCHA_PROVIDER=remote
    CAPTCHA_RELAY_URLS=https://my-mint-relay.hf.space,https://backup.example

Endpoints:
    GET  /health      -> {"ok": true, "mints": N}
    POST /mint        -> {"captcha_verify_param": "..."}   (fresh, single-use)

The whole point: the engine (API server) needs NO browser, NO Xvfb, NO
Chromium — it fetches params over HTTP. Browser-capable hosts become tiny
single-duty mint farms; CPU-light, storm-proof, individually replaceable.
"""

from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from captcha_worker import CaptchaWorker

app = FastAPI(title="glm2api mint-relay")
_lock = asyncio.Lock()
_worker: CaptchaWorker | None = None
_mints = 0
_started = time.time()


def _ensure_worker() -> CaptchaWorker:
    global _worker
    if _worker is None:
        _worker = CaptchaWorker()
        start = getattr(_worker, "start", None)
        if start is not None:
            res = start()
            if asyncio.iscoroutine(res):
                raise RuntimeError("call ensure_worker() from async context")
    return _worker


async def _get_worker() -> CaptchaWorker:
    global _worker
    async with _lock:
        if _worker is None:
            w = CaptchaWorker()
            start = getattr(w, "start", None)
            if start is not None:
                res = start()
                if asyncio.iscoroutine(res):
                    await res
            _worker = w
        return _worker


@app.get("/health")
async def health() -> dict:
    return {"ok": True, "provider": "mint-relay", "mints": _mints,
            "uptime_s": int(time.time() - _started)}


@app.post("/mint")
async def mint() -> JSONResponse:
    global _mints
    try:
        w = await _get_worker()
        res = w.mint()
        param = await res if asyncio.iscoroutine(res) else res
        if not param:
            return JSONResponse({"error": "mint returned empty"}, status_code=502)
        _mints += 1
        return {"captcha_verify_param": param}
    except Exception as e:  # noqa: BLE001
        # A dead worker must not poison the next mint — drop it so the next
        # call relaunches fresh.
        global _worker
        _worker = None
        return JSONResponse({"error": f"mint failed: {e}"}, status_code=502)


if __name__ == "__main__":
    import os

    import uvicorn
    uvicorn.run(app, host="0.0.0.0",
                port=int(os.getenv("PORT", "7860")),
                log_level="info")
