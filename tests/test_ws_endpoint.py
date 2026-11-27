"""A real WebSocket must register exactly one worker and release it on close.

This exists because the unit tests did NOT catch a NameError in the /worker/ws
handler: they drove WorkerHub directly and stubbed the socket, so the endpoint
body never ran. In production the handler raised before its try/finally, so
unregister() never fired and EVERY reconnect leaked a registration — one tab
reported as 60 workers, each with a dead socket, and completions were dispatched
into the void.

Anything that touches the /worker/ws endpoint must be covered by a real
connect/disconnect, not a stub.

Run: PYTHONPATH=. .venv/bin/python tests/test_ws_endpoint.py
"""
import asyncio
import json
import threading
import time

import uvicorn
import websockets

from glm2api import auth
from glm2api import server as S
from glm2api.worker import worker_hub

PORT = 8813

cfg = uvicorn.Config(S.app, host="127.0.0.1", port=PORT, log_level="error")
srv = uvicorn.Server(cfg)
threading.Thread(target=srv.run, daemon=True).start()
time.sleep(4)
assert srv.started, "uvicorn did not start"


def _session_cookie():
    """Mint an admin session cookie (the WS is gated on it)."""
    for name in ("issue_session", "new_session", "make_session", "create_session",
                 "sign", "make_token", "issue"):
        fn = getattr(auth, name, None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                continue
    return None


COOKIE = _session_cookie()
assert COOKIE, "could not mint an admin session cookie"
URL = f"ws://127.0.0.1:{PORT}/worker/ws"
HDR = {"Cookie": f"{auth.COOKIE_NAME}={COOKIE}"}


async def main():
    assert worker_hub.summary()["connected"] == 0, "hub not clean at start"

    # --- the endpoint body must actually run (this is what NameError broke) ---
    async with websockets.connect(URL, additional_headers=HDR) as ws:
        await ws.send(json.dumps({"type": "ping"}))
        reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
        assert reply.get("type") == "pong", f"no pong: {reply}"
        s = worker_hub.summary()
        assert s["connected"] == 1, f"expected 1 worker, got {s}"
        assert s["live"] == 1, f"worker should be live: {s}"
    await asyncio.sleep(0.5)
    s = worker_hub.summary()
    assert s["connected"] == 0, f"LEAK: worker survived close: {s}"

    # --- reconnect churn must not accumulate registrations ------------------
    for i in range(5):
        async with websockets.connect(URL, additional_headers=HDR) as ws:
            await ws.send(json.dumps({"type": "ping"}))
            await asyncio.wait_for(ws.recv(), timeout=5)
            assert worker_hub.summary()["connected"] == 1, \
                f"reconnect {i}: {worker_hub.summary()} — registrations accumulating"
        await asyncio.sleep(0.3)
    s = worker_hub.summary()
    assert s["connected"] == 0, f"LEAK after churn: {s}"

    # --- an unauthenticated socket must be refused and leak nothing ---------
    try:
        async with websockets.connect(URL) as ws:
            await asyncio.wait_for(ws.recv(), timeout=3)
    except Exception:
        pass
    await asyncio.sleep(0.3)
    s = worker_hub.summary()
    assert s["connected"] == 0, f"unauthenticated connect leaked a worker: {s}"

    print("ws endpoint: OK (register/release clean, no leak on churn or auth failure)")


asyncio.run(main())
srv.should_exit = True
