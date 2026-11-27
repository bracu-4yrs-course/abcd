import asyncio, types
from glm2api import server
from glm2api.zai_client import UpstreamError, CaptchaRejected, ModelAccessError
from glm2api.translate import OpenAITranslator

# ---- classifier unit checks ----
def c(detail, code): return server._classify_upstream_error(UpstreamError(detail, code))
assert c("Model is currently at capacity. Please try again later or switch to another model.", 200) == "rotate", "capacity->rotate"
assert c("Internal Server Error", 500) == "rotate", "500->rotate"
assert c("bad gateway", 502) == "rotate"
assert c("unauthorized (token expired/invalid)", 401) == "dead", "401->dead"
assert c("unauthorized", None) == "dead"
# IP flag / risk control style errors must bubble (we don't recognize them as transient)
assert c("Your IP has been flagged due to unusual activity", 403) == "bubble", "ipflag->bubble"
assert c("risk control triggered", 400) == "bubble"
assert c("some weird new error", 418) == "bubble"
print("classifier: OK")

# ---- rotation harness ----
class FakeTokens:
    def __init__(self, n): self._n=n; self.calls=[]; self.dead=[]
    has_registered=True
    def active_count(self): return self._n
    async def get(self, force_refresh=False):
        t=f"acct{len(self.calls)%self._n+1}"; self.calls.append(t); return t
    def report_dead(self, token): self.dead.append(token)

class FakeCaptcha:
    async def mint(self): return "cap"

def make_app(n, behavior):
    app=types.SimpleNamespace()
    zai=types.SimpleNamespace(tokens=FakeTokens(n))
    app.state=types.SimpleNamespace(zai=zai, captcha=FakeCaptcha())
    async def stream_completion(*, token, **kw):
        r=behavior(token)
        if isinstance(r, Exception): raise r
        yield {"type":"chat:completion","delta":{"role":"assistant","content":"hi"}}
        if False: yield
    zai.stream_completion=stream_completion
    return app

async def run(n, behavior):
    app=make_app(n, behavior)
    tr=OpenAITranslator("glm-5.2","cid",1, include_usage=False)
    out=[]
    async for ch in server._attempt_streams(app, model="glm-5.2", messages=[{"role":"user","content":"x"}],
        enable_thinking=False, reasoning_effort=None, params={}, translator=tr):
        out.append(ch)
    return app, out

def has_err(out): return any("error" in c for c in out)
def err_msg(out): return next((c["error"]["message"] for c in out if "error" in c), None)

async def main():
    cap=UpstreamError("Model is currently at capacity. Please try again later.",200)
    # A: rotate until success
    app,out=await run(5, lambda t: cap if t!="acct5" else "ok")
    assert not has_err(out), f"A expected success, got {err_msg(out)}"
    assert app.state.zai.tokens.calls[:5]==["acct1","acct2","acct3","acct4","acct5"], app.state.zai.tokens.calls
    print("A (rotate until success): OK ->", app.state.zai.tokens.calls)

    # B: all at capacity -> N+1 tries then stop
    app,out=await run(5, lambda t: cap)
    assert has_err(out), "B expected error"
    assert len(app.state.zai.tokens.calls)==6, f"B expected 6 got {app.state.zai.tokens.calls}"
    assert "account attempts failed" in err_msg(out), err_msg(out)
    print("B (all capacity, N+1 then stop): OK ->", app.state.zai.tokens.calls, "|", err_msg(out))

    # C: IP flag bubbles immediately
    app,out=await run(5, lambda t: UpstreamError("Your IP has been flagged",403))
    assert has_err(out) and len(app.state.zai.tokens.calls)==1, app.state.zai.tokens.calls
    assert "flagged" in err_msg(out)
    print("C (ip flag bubbles immediately): OK ->", err_msg(out))

    # D: 401 marks dead and rotates
    def beh_d(t): return "ok" if t=="acct3" else UpstreamError("unauthorized (token expired/invalid)",401)
    app,out=await run(5, beh_d)
    assert not has_err(out), f"D expected success got {err_msg(out)}"
    assert app.state.zai.tokens.dead==["acct1","acct2"], app.state.zai.tokens.dead
    print("D (401 dead+rotate then success): OK -> dead=",app.state.zai.tokens.dead)

    # E: tier error bubbles
    app,out=await run(5, lambda t: ModelAccessError("user level too low",403))
    assert has_err(out) and len(app.state.zai.tokens.calls)==1
    assert "token tier" in err_msg(out)
    print("E (tier error bubbles): OK ->", err_msg(out))

    # F: single account -> N+1 = 2 tries (lap + retry starter), then stop
    app,out=await run(1, lambda t: cap)
    assert has_err(out) and len(app.state.zai.tokens.calls)==2, app.state.zai.tokens.calls
    print("F (single account, N+1=2): OK ->", app.state.zai.tokens.calls)

    # G: guest mode (0 active) -> 1 try only
    app=make_app(1, lambda t: cap); app.state.zai.tokens._n=1
    app.state.zai.tokens.active_count=lambda:0
    tr=OpenAITranslator("glm-4.7","cid",1, include_usage=False)
    out=[ch async for ch in server._attempt_streams(app, model="glm-4.7",
        messages=[{"role":"user","content":"x"}], enable_thinking=False,
        reasoning_effort=None, params={}, translator=tr)]
    assert has_err(out) and len(app.state.zai.tokens.calls)==1, app.state.zai.tokens.calls
    print("G (guest, 1 try): OK ->", app.state.zai.tokens.calls)

    # H: persistent captcha rejection -> bubble on FIRST account, don't burn pool
    app,out=await run(5, lambda t: CaptchaRejected("FRONTEND_CAPTCHA_REQUIRED","FRONTEND_CAPTCHA_REQUIRED"))
    assert has_err(out), "H expected error"
    assert app.state.zai.tokens.calls==["acct1"], f"H should not rotate: {app.state.zai.tokens.calls}"
    assert "captcha rejected" in err_msg(out), err_msg(out)
    print("H (captcha exhaustion bubbles, no rotate): OK ->", app.state.zai.tokens.calls, "|", err_msg(out))

asyncio.run(main())
print("\nALL ROTATION TESTS PASSED")

# ---- INTERNAL_ERROR must ROTATE, not bubble -------------------------------
# z.ai fires a generic "Oops, something went wrong" / INTERNAL_ERROR
# intermittently on a perfectly valid request (measured live: the SAME prompt
# failed then succeeded seconds later, at every reasoning level). It used to
# classify as 'bubble', so the caller got nothing at all while an identical retry
# would have worked — the "sometimes I don't get any response" symptom.
assert c("Oops, something went wrong. Please refresh the page or try again later.",
         "INTERNAL_ERROR") == "rotate", "INTERNAL_ERROR must be retried"
assert c("Oops, something went wrong.", None) == "rotate", "match on detail alone"
assert c("please try again later", 200) == "rotate"
# a genuinely fatal error must still bubble immediately
assert c("Your IP has been flagged due to unusual activity", 403) == "bubble"
assert c("risk control triggered", 400) == "bubble"
assert c("some weird new error", 418) == "bubble"
print("INTERNAL_ERROR rotation: OK")
