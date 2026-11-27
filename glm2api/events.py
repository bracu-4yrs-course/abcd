"""Live event bus for the dev web (/dev).

A bounded in-memory ring of timestamped events. The SSE endpoint diffs the
ring by a monotonically-increasing ``seq`` — no queues, no futures — which
makes emit() safe to call from ANY thread (the FeiLin keeper thread emits
mints/harvests while the event loop serves the page). emit() can never raise
into a request path; telemetry must not break the completion flow (same
design rule as the dashboard v2 DB calls).

``current_request`` is a ContextVar holding the request id (short form of the
client's request id, or a fresh uuid). _attempt_streams sets it once per
completion; emit() stamps it onto every event so the dev feed can group "all
actions that served THIS request" (egress pick -> captcha source -> errors
-> done)."""
from __future__ import annotations

import contextvars
import itertools
import time
from collections import deque
from typing import Any

_RING: "deque[dict[str, Any]]" = deque(maxlen=600)
_SEQ = itertools.count(1)

# Short id of the request being served on this task/context (None = background).
current_request: contextvars.ContextVar = contextvars.ContextVar("devweb_req", default=None)


def emit(_kind: str, **data: Any) -> None:
    try:
        ev: dict[str, Any] = {"seq": next(_SEQ), "ts": round(time.time() * 1000)}
        ev.update(data)
        ev["req"] = current_request.get()
        ev["kind"] = _kind  # reserved — a caller's `kind` kwarg can't clobber it
        _RING.append(ev)
    except Exception:  # noqa: BLE001 — telemetry must never break a request
        pass


def since(seq: int) -> list[dict[str, Any]]:
    """Events with seq greater than the given cursor."""
    return [e for e in _RING if e["seq"] > seq]


def counters() -> dict[str, int]:
    c: dict[str, int] = {}
    for ev in _RING:
        c[ev["kind"]] = c.get(ev["kind"], 0) + 1
    return c

