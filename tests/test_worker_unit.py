"""Unit test: _attempt_streams uses the browser worker when one is connected,
and falls back to the server-side egress when none is. No network/browser."""
import asyncio, types
from glm2api import server
from glm2api.translate import OpenAITranslator
from glm2api.zai_client import UpstreamError


class FakeTokens:
    has_registered = False
    def __init__(self): self.calls = []
    def active_count(self): return 0
    async def get(self, force_refresh=False): self.calls.append("t"); return "tok"
    def report_dead(self, t): pass


class FakeCaptcha:
    def __init__(self): self.minted = 0
    async def mint(self): self.minted += 1; return "cap"


def make_app(server_used_flag):
    app = types.SimpleNamespace()
    zai = types.SimpleNamespace(tokens=FakeTokens())
    async def stream_completion(**kw):
        server_used_flag.append(True)
        yield {"phase": "answer", "delta_content": "FROM-SERVER", "done": True}
    zai.stream_completion = stream_completion
    app.state = types.SimpleNamespace(zai=zai, captcha=FakeCaptcha())
    return app


class FakeHub:
    def __init__(self, on=True): self.on = on; self.dispatched = []
    def has_worker(self): return self.on
    async def dispatch(self, *, token, model, messages, enable_thinking, reasoning_effort,
                       params, web_search=False):
        self.dispatched.append(token)
        yield {"phase": "answer", "delta_content": "FROM-BROWSER", "done": True}


async def drive(app):
    tr = OpenAITranslator("glm-4.7", "cid", 1, include_usage=False)
    out = []
    async for ch in server._attempt_streams(app, model="glm-4.7",
        messages=[{"role": "user", "content": "x"}], enable_thinking=False,
        reasoning_effort=None, params={}, translator=tr):
        out.append(ch)
    text = "".join(c["choices"][0]["delta"].get("content", "")
                   for c in out if c.get("choices") and "error" not in c)
    return out, text


async def main():
    orig = server.worker_hub
    try:
        # A: worker connected → egress via the browser worker, server NOT used
        hub = FakeHub(on=True); server.worker_hub = hub
        server_used = []; app = make_app(server_used)
        out, text = await drive(app)
        assert "FROM-BROWSER" in text, f"A expected browser egress, got {text!r}"
        assert hub.dispatched == ["tok"], hub.dispatched
        assert not server_used, "A: server-side stream_completion must NOT run when a worker is present"
        assert app.state.captcha.minted == 0, "A: must not mint a server captcha when worker present"
        print("A (worker connected → browser egress, no server captcha): OK")

        # B: no worker → fall back to server-side egress + server captcha
        hub = FakeHub(on=False); server.worker_hub = hub
        server_used = []; app = make_app(server_used)
        out, text = await drive(app)
        assert "FROM-SERVER" in text, f"B expected server egress, got {text!r}"
        assert server_used == [True], "B: server-side path must run"
        assert app.state.captcha.minted == 1, "B: server captcha must be minted"
        print("B (no worker → server egress + server captcha): OK")
    finally:
        server.worker_hub = orig

    print("\nWORKER SERVER-INTEGRATION TESTS PASSED")


asyncio.run(main())
