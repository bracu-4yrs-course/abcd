"""End-to-end check that model-id suffixes reach the upstream request body.

Drives server.chat_completions with a fake ZaiClient and asserts on the features
dict that build_body would produce, so a regression in the wiring (not just the
parser) is caught.

Run: PYTHONPATH=. .venv/bin/python tests/test_suffix_routing.py
"""
import asyncio, json, types

from glm2api import server
from glm2api.zai_client import build_body

# ---- build_body: the shapes verified against the live frontend --------------
b = build_body("glm-5.2", [], "hi", enable_thinking=True, reasoning_effort="max",
               params={}, captcha_param=None, web_search=False)
assert b["features"]["enable_thinking"] is True
assert b["features"]["reasoning_effort"] == "max"
assert b["features"]["web_search"] is False, "web_search is always false upstream"
assert b["features"]["auto_web_search"] is False
assert "mcp_servers" not in b, "no search -> no mcp_servers key"

b = build_body("glm-5.2", [], "hi", enable_thinking=True, reasoning_effort="high",
               params={}, captcha_param=None, web_search=True)
assert b["features"]["auto_web_search"] is True, "search rides auto_web_search"
assert b["features"]["web_search"] is False, "still false even when searching"
assert b["mcp_servers"] == ["advanced-search"], b.get("mcp_servers")
assert b["features"]["reasoning_effort"] == "high", "search+thinking coexist"

b = build_body("glm-5.2", [], "hi", enable_thinking=False, reasoning_effort=None,
               params={}, captcha_param=None, web_search=False)
assert b["features"]["enable_thinking"] is False
assert "reasoning_effort" not in b["features"], "no level when thinking is off"
print("build_body: OK")


# ---- server wiring ---------------------------------------------------------
CAPS = {
    "glm-5.2": {"think": True, "skip_think": True, "reasoning_effort": True, "web_search": True},
    "GLM-5.1": {"think": True, "skip_think": True, "web_search": True},
}
IDS = ["glm-5.2", "GLM-5.1", "glm-4.7"]


class FakeTokens:
    has_registered = True
    pool = None
    def active_count(self): return 1
    async def get(self, force_refresh=False): return "tok"
    def report_dead(self, token): pass


def make_app(captured):
    app = types.SimpleNamespace()
    zai = types.SimpleNamespace(tokens=FakeTokens())

    async def stream_completion(**kw):
        captured.update(kw)
        yield {"phase": "answer", "delta_content": "hi", "done": True}

    zai.stream_completion = stream_completion
    zai.list_models = None  # unused: we preload the cache
    captcha = types.SimpleNamespace(mint=lambda: _done(None))
    app.state = types.SimpleNamespace(zai=zai, captcha=captcha,
                                      models_cache=IDS, model_caps=CAPS,
                                      models_cache_ts=9e18)  # never expire
    return app


def _done(v):
    f = asyncio.Future()
    f.set_result(v)
    return f


class FakeRequest:
    def __init__(self, body): self._b = body
    async def json(self): return self._b


def run(model, **extra):
    """POST one completion and return the kwargs handed to stream_completion."""
    captured = {}
    app = make_app(captured)
    real_app, server.app = server.app, app
    try:
        body = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
        body.update(extra)
        resp = asyncio.run(server.chat_completions(FakeRequest(body), authorization=None))
    finally:
        server.app = real_app
    return captured, resp


# bare id: no overrides, thinking defaults on, no search
c, _ = run("glm-5.2")
assert c["model"] == "glm-5.2", c["model"]
assert c["enable_thinking"] is True
assert c["reasoning_effort"] is None, "bare id must not force a level"
assert c["web_search"] is False

# -max / -high
c, _ = run("glm-5.2-max")
assert (c["model"], c["reasoning_effort"], c["enable_thinking"]) == ("glm-5.2", "max", True), c
c, _ = run("glm-5.2-high")
assert (c["model"], c["reasoning_effort"]) == ("glm-5.2", "high"), c

# -nothink
c, _ = run("glm-5.2-nothink")
assert c["enable_thinking"] is False and c["reasoning_effort"] is None, c

# -search, and combined with a level
c, _ = run("glm-5.2-search")
assert c["web_search"] is True and c["model"] == "glm-5.2", c
c, _ = run("glm-5.2-max-search")
assert (c["reasoning_effort"], c["web_search"]) == ("max", True), c

# GLM-5.1 lacks reasoning_effort -> level dropped, model still right
c, _ = run("GLM-5.1-max")
assert c["model"] == "GLM-5.1" and c["reasoning_effort"] is None, c
c, _ = run("GLM-5.1-nothink")
assert c["enable_thinking"] is False, c

# unknown suffix-free id falls back to the default model (existing behaviour)
c, _ = run("glm-4.6")
assert c["model"] == "glm-4.7", c["model"]

# suffix beats a conflicting body field (Janitor can only set the id)
c, _ = run("glm-5.2-nothink", enable_thinking=True)
assert c["enable_thinking"] is False, "id suffix must win over body"
c, _ = run("glm-5.2-max", reasoning_effort="high")
assert c["reasoning_effort"] == "max", "id suffix must win over body"

# body still works on its own when no suffix is given
c, _ = run("glm-5.2", enable_thinking=False)
assert c["enable_thinking"] is False, c
c, _ = run("glm-5.2", reasoning_effort="high")
assert c["reasoning_effort"] == "high", c

# response echoes the requested id, suffix included
c, resp = run("glm-5.2-max-search")
payload = json.loads(resp.body.decode())
assert payload["model"] == "glm-5.2-max-search", payload["model"]

print("server routing: OK")


# ---- /v1/models advertises variants ---------------------------------------
def list_ids():
    app = make_app({})
    real_app, server.app = server.app, app
    try:
        return [m["id"] for m in asyncio.run(server.list_models(authorization=None))["data"]]
    finally:
        server.app = real_app


ids = list_ids()
for want in ("glm-5.2", "glm-5.2-max", "glm-5.2-high", "glm-5.2-nothink",
             "glm-5.2-search", "glm-5.2-max-search", "GLM-5.1-nothink"):
    assert want in ids, f"{want} missing from /v1/models: {ids}"
assert "GLM-5.1-max" not in ids, "must not advertise an unsupported level"
assert len(ids) == len(set(ids)), "duplicate ids advertised"
print(f"/v1/models: OK ({len(ids)} ids)")
print("suffix routing: ALL OK")
