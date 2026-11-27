"""Gating proof: coding-bridge machinery must ONLY engage for cd: models.

Drives server.chat_completions with a fake upstream and asserts on exactly
what reaches it for bare vs cd: requests: sentinel prompt, few-shot priming,
tool registration, tool_calls parsing.  Also proves prompt INJECTIONS apply to
both (they're an operator feature, not coding machinery) — while the sentinel
protocol never touches a bare request.

Run: PYTHONPATH=. python tests/test_cd_gating.py
"""
import asyncio
import json
import types

from glm2api import server
from glm2api.coding import SENTINEL

IDS = ["glm-5.2", "glm-5.3"]


class FakeTokens:
    has_registered = True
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
    captcha = types.SimpleNamespace(mint=lambda: _done("fake-captcha"))
    app.state = types.SimpleNamespace(
        zai=zai, captcha=captcha, models_cache=IDS, model_caps={},
        models_cache_ts=9e18)
    return app


def _done(v):
    f = asyncio.Future()
    f.set_result(v)
    return f


class FakeRequest:
    def __init__(self, body):
        self._b = body
    async def json(self):
        return self._b


TOOLS = [{"type": "function", "function": {
    "name": "Bash", "description": "run a command",
    "parameters": {"type": "object", "properties": {
        "command": {"type": "string"}}, "required": ["command"]}}}]


def run(model, with_tools=True):
    captured = {}
    app = make_app(captured)
    real_app, server.app = server.app, app
    try:
        body = {"model": model, "stream": False,
                "messages": [{"role": "system", "content": "BASE SYSTEM"},
                             {"role": "user", "content": "hi"}]}
        if with_tools:
            body["tools"] = TOOLS
        asyncio.run(server.chat_completions(FakeRequest(body), authorization=None))
    finally:
        server.app = real_app
    return captured


ok = True


def check(label, cond):
    global ok
    print(("PASS" if cond else "FAIL"), "-", label)
    if not cond:
        ok = False


# ---- cd: model: full machinery engages -------------------------------------
c = run("cd:glm-5.2")
msgs = c["messages"]
sys_text = " ".join((m.get("content") or "") for m in msgs if m.get("role") == "system")
all_text = " ".join((m.get("content") or "") for m in msgs)
check("cd: sentinel protocol in prompt", SENTINEL in sys_text)
check("cd: tool schema compiled", "Bash" in sys_text and "run a command" in sys_text)
check("cd: few-shot priming present",
      any(m.get("role") == "assistant" and "Understood" in (m.get("content") or "") for m in msgs)
      and any("[protocol reminder]" in (m.get("content") or "") for m in msgs))

# ---- bare model: ZERO coding machinery -------------------------------------
c = run("glm-5.2")
msgs = c["messages"]
all_text = " ".join((m.get("content") or "") for m in msgs)
check("bare: no sentinel", SENTINEL not in all_text)
check("bare: no protocol reminder", "[protocol reminder]" not in all_text)
check("bare: no compiled tools", "run a command" not in all_text)
check("bare: system prompt untouched",
      any(m.get("role") == "system" and m.get("content") == "BASE SYSTEM" for m in msgs))
check("bare: message count unchanged", len(msgs) == 2)

# ---- bare model even with tools in the body: still untouched ---------------
# (openai clients may send tools to any model; without cd: we must ignore them)
c = run("glm-5.2", with_tools=True)
msgs = c["messages"]
all_text = " ".join((m.get("content") or "") for m in msgs)
check("bare+tools: no sentinel", SENTINEL not in all_text)
check("bare+tools: no tool compilation", "run a command" not in all_text)
check("bare+tools: no priming", "Understood" not in all_text)

# ---- injections apply to BOTH (operator feature, by design) ----------------
from glm2api import db
row = db.add_injection("gating-test", "GATING-MARKER-X7", role="user",
                       position="after_system", model_filter="")
try:
    c = run("cd:glm-5.2", with_tools=False)
    cd_text = " ".join((m.get("content") or "") for m in c["messages"])
    check("injection reaches cd: request", "GATING-MARKER-X7" in cd_text)

    c = run("glm-5.2", with_tools=False)
    bare_text = " ".join((m.get("content") or "") for m in c["messages"])
    check("injection reaches bare request (by design)", "GATING-MARKER-X7" in bare_text)
    check("injection carries no sentinel contamination", SENTINEL not in bare_text)
finally:
    db.delete_injection(row["id"])

print("ALL OK" if ok else "FAILURES PRESENT")
raise SystemExit(0 if ok else 1)
