"""Frozen worker tabs must not swallow requests.

A backgrounded tab can hold its WebSocket open while being unable to run JS
(Chrome clamps hidden-tab timers and eventually freezes the page). If the hub
still counts it as available, every completion is dispatched into the void and
hangs until the 180s job timeout. These checks pin the eviction behaviour.

Run: PYTHONPATH=. .venv/bin/python tests/test_worker_stale.py
"""
import time

from glm2api import worker as W
from glm2api.worker import STALE_AFTER, Worker, WorkerHub


class FakeWS:
    def __init__(self): self.sent = []
    async def send_text(self, s): self.sent.append(s)


def mk(hub, age=0.0):
    w = hub.register(FakeWS(), agent="test")
    w.last_seen = time.monotonic() - age
    return w


# ---- a fresh worker is live and pickable ----------------------------------
hub = WorkerHub()
w = mk(hub)
assert w.alive is True
assert hub.has_worker() is True
assert hub.pick() is w

# ---- a silent worker goes stale -------------------------------------------
w.last_seen = time.monotonic() - (STALE_AFTER + 5)
assert w.alive is False, "no frames for > STALE_AFTER must mark it stale"
assert hub.has_worker() is False, \
    "has_worker must be False so the server falls back to its own egress"
assert hub.pick() is None, "a frozen tab must never be picked"

# ---- any frame revives it -------------------------------------------------
w.on_frame({"type": "pong"})
assert w.alive is True, "a frame is proof of life"
assert hub.has_worker() is True
assert hub.pick() is w

# touch() alone also revives (used by the WS loop on raw traffic)
w.last_seen = time.monotonic() - (STALE_AFTER + 5)
assert w.alive is False
w.touch()
assert w.alive is True

# ---- a BUSY worker is trusted even while silent ---------------------------
# Mid-stream a model can think for a long time between chunks; evicting then
# would kill a working request.
w.last_seen = time.monotonic() - (STALE_AFTER * 3)
w._jobs["job1"] = object()          # pretend one job is in flight
assert w.busy == 1
assert w.alive is True, "an in-flight job is itself proof of life"
assert hub.pick() is w
del w._jobs["job1"]
assert w.alive is False, "once idle again, staleness applies"

# ---- mixed pool: only live workers are picked ------------------------------
hub = WorkerHub()
dead = mk(hub, age=STALE_AFTER + 10)
live = mk(hub, age=0.0)
assert hub.has_worker() is True
for _ in range(6):                   # round-robin must never land on the dead one
    assert hub.pick() is live, "picked a stale worker"
s = hub.summary()
assert s["connected"] == 2 and s["live"] == 1, s

# all stale -> no worker at all
live.last_seen = time.monotonic() - (STALE_AFTER + 1)
assert hub.has_worker() is False and hub.pick() is None
assert hub.summary()["live"] == 0

# ---- unregister still unblocks in-flight jobs -----------------------------
hub = WorkerHub()
w = mk(hub)
import asyncio


async def check_fail_all():
    gen = w.run_job({"model": "glm-4.7"}, timeout=5.0)
    task = asyncio.ensure_future(gen.__anext__())
    await asyncio.sleep(0.05)         # let the job register
    hub.unregister(w)                 # simulates the tab closing
    try:
        await asyncio.wait_for(task, timeout=2.0)
    except W.UpstreamError as e:
        return f"raised {e}"
    except asyncio.TimeoutError:
        return "HUNG"
    except StopAsyncIteration:
        return "stopped"
    return "yielded"


res = asyncio.run(check_fail_all())
assert res.startswith("raised"), f"disconnect must fail in-flight jobs fast, got {res}"

# sanity: the ping interval must be well under the staleness window, or a live
# tab would be evicted between heartbeats.
assert W.PING_INTERVAL * 3 <= STALE_AFTER, \
    f"PING_INTERVAL={W.PING_INTERVAL} too close to STALE_AFTER={STALE_AFTER}"

print("worker staleness: OK")
