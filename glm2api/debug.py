"""Runtime-toggleable flow tracer for the cd: tool bridge.

Enable via env (GLM2API_DEBUG=1) at boot, or at runtime through the admin
endpoint (POST /admin/api/debuglog {"on": true}) — useful on HF Spaces where
you can't set env vars without a rebuild.  Events go to an in-memory ring
buffer (last N records) AND optionally stderr / a file.  The admin endpoint
GETs the buffer, so failing requests can be inspected live.

Records: request summary -> raw upstream SSE events -> parser decisions ->
outgoing chunks.  Strings truncated to keep records small.
"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import deque
from threading import Lock

_enabled = os.getenv("GLM2API_DEBUG", "").lower() in ("1", "true", "yes")
_file = os.getenv("GLM2API_DEBUG_FILE", "")
_MAX = int(os.getenv("GLM2API_DEBUG_MAX", "600"))
_RING = int(os.getenv("GLM2API_DEBUG_RING", "3000"))

_lock = Lock()
_ring: deque = deque(maxlen=_RING)
_dropped = 0  # records discarded while the tracer was off


def is_on() -> bool:
    return _enabled


def set_on(on: bool) -> None:
    global _enabled
    _enabled = bool(on)


def _cut(s: str, n: int = _MAX) -> str:
    s = s if isinstance(s, str) else str(s)
    s = s.replace("\n", "\\n")
    return s if len(s) <= n else s[:n] + f"…(+{len(s) - n})"


def dbg(kind: str, **data) -> None:
    if not _enabled:
        global _dropped
        _dropped += 1
        return
    rec = {"t": round(time.time(), 3), "kind": kind}
    rec.update(data)
    line = json.dumps(rec, ensure_ascii=False, default=str)
    with _lock:
        _ring.append(line)
    if _file:
        try:
            with open(_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
    else:
        print("DBG " + line, file=sys.stderr, flush=True)


def snapshot(last: int = 500, kind: str | None = None) -> dict:
    """Return the last N records (optionally filtered by kind) + stats."""
    with _lock:
        lines = list(_ring)
    if kind:
        lines = [l for l in lines if f'"kind": "{kind}"' in l]
    tail = lines[-last:]
    return {
        "enabled": _enabled,
        "total": len(lines),
        "returned": len(tail),
        "dropped_while_off": _dropped,
        "records": tail,
    }


def clear() -> None:
    global _dropped
    with _lock:
        _ring.clear()
        _dropped = 0
