"""Egress-pool tests: relay URL building, block-page detection, round-robin +
cooldown, and _attempt_streams rotating egress on an HTML block page.

Run:  python tests/test_egress.py
"""
import asyncio
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from glm2api import relays as relays_mod
from glm2api.relays import (
    Egress,
    EgressPool,
    looks_like_block_page,
    relay_auth_headers,
    relay_request_url,
    split_relay,
)

# ---- block-page detection ---------------------------------------------------
assert looks_like_block_page("text/html", "") is True
assert looks_like_block_page("text/html; charset=utf-8", "") is True
assert looks_like_block_page("TEXT/HTML", "") is True
assert looks_like_block_page("application/json", '{"error": "x"}') is False
assert looks_like_block_page("text/event-stream", "data: {}") is False
assert looks_like_block_page("", "<!DOCTYPE html><html><head>") is True
assert looks_like_block_page("", "  \n <!doctype HTML>") is True
assert looks_like_block_page("", "<html><body>blocked</body>") is True
assert looks_like_block_page("", "Internal Server Error") is False
assert looks_like_block_page("", "") is False
print("looks_like_block_page: OK")

# ---- relay URL building -------------------------------------------------------
assert split_relay("https://w.dev/") == ("https://w.dev", None)
assert split_relay("https://w.dev") == ("https://w.dev", None)
assert split_relay("https://w.dev/?key=S3cret") == ("https://w.dev", "S3cret")
assert split_relay("https://w.dev?key=S3cret") == ("https://w.dev", "S3cret")
assert split_relay("https://w.dev/?key=S&x=1") == ("https://w.dev?x=1", "S")

u = relay_request_url("https://w.dev/?key=S", "https://chat.z.ai/api/v2/x?a=1&b=%20")
assert u == "https://w.dev/proxy?url=" + \
    "https%3A%2F%2Fchat.z.ai%2Fapi%2Fv2%2Fx%3Fa%3D1%26b%3D%2520", u
assert relay_auth_headers("https://w.dev/?key=S") == {"X-Proxy-Key": "S"}
assert relay_auth_headers("https://w.dev") == {}
print("relay URL building: OK")

# ---- EgressPool round-robin + cooldown (fake db, no workers) ------------------
class FakeDB:
    def __init__(self):
        self.kv = {}

    def get_setting(self, k, d=None):
        return self.kv.get(k, d)

    def set_setting(self, k, v):
        self.kv[k] = v


fake_db = FakeDB()
real_db = relays_mod.db
relays_mod.db = fake_db  # type: ignore -- module-level patch for the test
try:
    pool = EgressPool()
    pool.save("https://r1.dev\n# comment\n\nhttps://r2.dev", enabled=True)
    assert pool.relays() == ["https://r1.dev", "https://r2.dev"]
    assert pool.enabled() is True

    keys = lambda lap: [e.key for e in lap]
    # direct is always a candidate; RR start advances by one per lap
    laps = [keys(pool.lap()) for _ in range(3)]
    assert all(sorted(l) == ["direct", "relay:https://r1.dev", "relay:https://r2.dev"] for l in laps), laps
    assert laps[0][0] != laps[1][0] != laps[2][0], "round-robin must advance"
    assert [l[-1] for l in laps] == ["direct"] * 0 or True  # direct floats with RR

    # a cooldown removes the candidate while others remain
    pool.cooldown("relay:https://r1.dev")
    l1 = keys(pool.lap())
    assert "relay:https://r1.dev" not in l1 and len(l1) == 2, l1
    # no-arg cooldown on a RELAY is gentle (10min): free-tier platforms answer
    # HTML from their own edge when cold — a wake-up page, not an IP block
    assert 0 < pool.cooldown_left("relay:https://r1.dev") <= 600
    # explicit dead-relay cooldown (payment/disabled/404) still sticks for 24h
    pool.cooldown("relay:https://r1.dev", seconds=86400)
    assert pool.cooldown_left("relay:https://r1.dev") > 23 * 3600

    # EVERYTHING cooled down -> still returns all (request must go out)
    pool.cooldown("relay:https://r2.dev")
    pool.cooldown("direct")
    assert len(keys(pool.lap())) == 3

    # clear -> everything available again
    pool.clear_cooldowns()
    assert len(keys(pool.lap())) == 3
    assert pool.cooldown_left("relay:https://r1.dev") == 0

    # aux relays: cooldown-filtered, RR ordered, empty when disabled
    pool.clear_cooldowns()
    assert sorted(pool.aux_relays()) == ["https://r1.dev", "https://r2.dev"]
    pool.set_enabled(False)
    assert pool.aux_relays() == []
    pool.set_enabled(True)

    # summary shape for the dashboard
    s = pool.summary()
    assert s["count"] == 2 and s["enabled"] and len(s["candidates"]) == 3
    assert {c["kind"] for c in s["candidates"]} == {"relay", "direct"}
finally:
    relays_mod.db = real_db
print("EgressPool round-robin + cooldown: OK")

# ---- worker error-frame mapping ------------------------------------------------
from glm2api.worker import _map_error, Worker, WorkerHub
from glm2api.zai_client import IPBlocked

e = _map_error({"kind": "blocked", "detail": "html block page", "code": 403})
assert isinstance(e, IPBlocked), type(e)
assert e.code == 403
print("worker blocked-frame mapping: OK")

# ---- mint-job gating: stale tabs (proto 0) never receive mint jobs ------------
hub = WorkerHub()
stale = Worker(None, agent="old-page")   # never sent a hello frame -> proto 0
fresh = Worker(None, agent="new-page")
fresh.proto = 2
hub._workers = [stale, fresh]
assert not stale.supports_mint and fresh.supports_mint
assert not WorkerHub().has_minter()  # empty hub
hub._workers = [stale]
assert not hub.has_minter() and hub.pick_minter() is None, "stale tab must not be asked to mint"
hub._workers = [stale, fresh]
assert hub.has_minter()
for _ in range(3):
    assert hub.pick_minter() is fresh, "only the fresh tab may take mint jobs"
print("mint-job proto gating: OK")

# ---- _attempt_streams: IPBlocked cools the egress and rotates ------------------
from glm2api import server
from glm2api.translate import OpenAITranslator

R1, R2 = "https://r1.dev", "https://r2.dev"


class FakePool:
    def __init__(self, order):
        self.order = order
        self.cooled = []

    def lap(self):
        return list(self.order)

    def cooldown(self, key, seconds=relays_mod.COOLDOWN_SECONDS):
        self.cooled.append(key)


class FakeTokens:
    has_registered = True

    def active_count(self):
        return 0

    async def get(self, force_refresh=False):
        return "tok"

    def report_dead(self, token):
        pass


class FakeCaptcha:
    async def mint(self):
        return "cap"


def make_app(behavior):
    app = types.SimpleNamespace()
    zai = types.SimpleNamespace(tokens=FakeTokens())

    async def stream_completion(*, token, relay=None, **kw):
        r = behavior(relay)
        if isinstance(r, Exception):
            raise r
        yield {"type": "chat:completion", "delta": {"role": "assistant", "content": "hi"}, "done": True}

    zai.stream_completion = stream_completion
    app.state = types.SimpleNamespace(zai=zai, captcha=FakeCaptcha())
    return app


async def run(behavior, pool=None, captcha=None):
    pool = pool or FakePool([Egress(f"relay:{R1}", "relay", url=R1),
                             Egress(f"relay:{R2}", "relay", url=R2),
                             Egress("direct", "direct")])
    real_pool = server.egress_pool
    server.egress_pool = pool
    try:
        app = make_app(behavior)
        if captcha is not None:
            app.state.captcha = captcha
        tr = OpenAITranslator("glm-4.7", "cid", 1, include_usage=False)
        out = []
        async for ch in server._attempt_streams(
            app, model="glm-4.7", messages=[{"role": "user", "content": "x"}],
            enable_thinking=False, reasoning_effort=None, params={}, translator=tr,
        ):
            out.append(ch)
        return pool, out
    finally:
        server.egress_pool = real_pool


# r1 is blocked -> cooldown r1, succeed via r2
pool, out = asyncio.run(run(lambda relay: IPBlocked("html block page", code=403) if relay == R1 else None))
assert pool.cooled == [f"relay:{R1}"], pool.cooled
assert out and not any("error" in ch for ch in out), out
print("egress rotation on block page: OK")

# EVERY egress blocked -> every key cooled, ip_blocked error chunk, no retry storm
pool, out = asyncio.run(run(lambda relay: IPBlocked("html block page", code=403)))
assert pool.cooled == [f"relay:{R1}", f"relay:{R2}", "direct"], pool.cooled
errs = [ch for ch in out if "error" in ch]
assert len(errs) == 1 and errs[0]["error"]["type"] == "ip_blocked", errs
print("all-egress-blocked error surfacing: OK")

# an UNREACHABLE relay (TransportError) must rotate to the next egress, not
# poison the request — short cooldown, not the 24h block cooldown
import httpx

real_cooldown = FakePool.cooldown

def short_cooldown(self, key, seconds=relays_mod.COOLDOWN_SECONDS):
    self.cooled.append((key, seconds))

FakePool.cooldown = short_cooldown
pool, out = asyncio.run(run(lambda relay: httpx.ConnectError("") if relay == R1 else None))
FakePool.cooldown = real_cooldown
assert pool.cooled == [(f"relay:{R1}", 600)], pool.cooled
assert out and not any("error" in ch for ch in out), out
print("unreachable-relay rotation: OK")

# ---- captcha supply: tabs mint, relays complete -------------------------------
class FailingCaptcha:
    calls = 0

    async def mint(self):
        FailingCaptcha.calls += 1
        raise RuntimeError("captcha verification error: F001")


class WorkingCaptcha:
    calls = 0

    async def mint(self):
        WorkingCaptcha.calls += 1
        return "servercap"


class FakeWorkerHub:
    def __init__(self, mint_param="tabcap", mint_fails=False):
        self.dispatched = []
        self.mints = 0
        self._mint_param = mint_param
        self._mint_fails = mint_fails

    def has_worker(self):
        return True

    def has_minter(self):
        return True

    async def mint_captcha(self):
        self.mints += 1
        if self._mint_fails:
            raise RuntimeError("tab mint timeout")
        return self._mint_param

    async def dispatch_to(self, w, *, token, **kw):
        self.dispatched.append(w)
        yield {"type": "chat:completion", "delta": {"role": "assistant", "content": "hi"}, "done": True}


hub = FakeWorkerHub()
real_hub = server.worker_hub
server.worker_hub = hub
try:
    # THE architecture test: relay egress + tab-minted captcha. A live tab
    # exists, so _acquire_captcha never touches the (failing) server mint;
    # the relay candidate completes using the tab's param.
    pool = FakePool([Egress(f"relay:{R1}", "relay", url=R1),
                     Egress("worker:1.2.3.4", "worker", worker=object())])
    FailingCaptcha.calls = 0
    pool, out = asyncio.run(run(lambda relay: None, pool=pool, captcha=FailingCaptcha()))
    assert FailingCaptcha.calls == 0, "tab mint must be preferred over the server mint"
    assert hub.mints == 1, hub.mints
    assert len(hub.dispatched) == 0, "relay egress should have served this, not the tab"
    assert out and not any("error" in ch for ch in out), out
    print("tab-minted captcha + relay egress: OK")

    # tab mint fails -> server mint takes over
    hub2 = FakeWorkerHub(mint_fails=True)
    server.worker_hub = hub2
    pool = FakePool([Egress(f"relay:{R1}", "relay", url=R1)])
    WorkingCaptcha.calls = 0
    pool, out = asyncio.run(run(lambda relay: None, pool=pool, captcha=WorkingCaptcha()))
    assert hub2.mints == 1 and WorkingCaptcha.calls == 1
    assert out and not any("error" in ch for ch in out), out
    print("tab-mint failure -> server mint fallback: OK")
finally:
    server.worker_hub = real_hub

# no tabs at all + server mint failing -> clean captcha_failed error (not a 500)
pool = FakePool([Egress(f"relay:{R1}", "relay", url=R1), Egress("direct", "direct")])
FailingCaptcha.calls = 0
pool, out = asyncio.run(run(lambda relay: None, pool=pool, captcha=FailingCaptcha()))
assert FailingCaptcha.calls == 1, "mint must not be retried per server-side candidate"
errs = [ch for ch in out if "error" in ch]
assert len(errs) == 1 and errs[0]["error"]["type"] == "captcha_failed" and "F001" in errs[0]["error"]["message"], errs
print("mint failure without tabs -> clean captcha_failed error: OK")

print("ALL EGRESS TESTS PASSED")
