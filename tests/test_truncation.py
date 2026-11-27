"""A cut-off reply must never be presented as a complete one.

Three failure modes the user hit — "sometimes full, sometimes nothing, sometimes
cut off" — traced to the same flaw: any upstream error was ignored once ANY chunk
had arrived (including a *thinking* chunk). The stream then ended with
finish_reason "stop" and no error, so a truncated answer was indistinguishable
from a finished one.

Rules pinned here:
  * error BEFORE any content        -> retryable (rotate accounts)
  * error MID-ANSWER                -> TruncatedStream, finish_reason "length"
  * error AFTER done:true           -> genuinely spurious, ignored
  * stream ends with no done:true   -> TruncatedStream (silent hangup)

Run: PYTHONPATH=. .venv/bin/python tests/test_truncation.py
"""
import asyncio

from glm2api.translate import OpenAITranslator
from glm2api.zai_client import TruncatedStream, UpstreamError


# --- translator: honest close-out ------------------------------------------
tr = OpenAITranslator("glm-5.2", "cid", 1, include_usage=False)
assert not tr.started, "nothing emitted yet"
tr.feed({"phase": "thinking", "delta_content": "hmm"})
assert tr.started, "reasoning counts as started (a retry would duplicate it)"

tr = OpenAITranslator("glm-5.2", "cid", 1, include_usage=False)
list(tr.feed({"phase": "answer", "delta_content": "The answer is "}))
chunks = tr.truncated_chunks("upstream died")
assert len(chunks) == 1, chunks
c = chunks[0]
assert c["choices"][0]["finish_reason"] == "length", \
    f"truncation must NOT report 'stop': {c['choices'][0]}"
assert c["error"]["type"] == "truncated", c.get("error")
assert "upstream died" in c["error"]["message"], c["error"]
# idempotent: a later _finish_chunks must not re-close the stream
assert tr.truncated_chunks("again") == []
assert tr._finish_chunks() == []

# a normal finish still says "stop", with no error field
tr2 = OpenAITranslator("glm-5.2", "cid", 1, include_usage=False)
list(tr2.feed({"phase": "answer", "delta_content": "hi"}))
fin = tr2._finish_chunks()[0]
assert fin["choices"][0]["finish_reason"] == "stop", fin
assert "error" not in fin, fin


# --- client: which errors abort, which are ignored --------------------------
class FakeResp:
    status_code = 200
    headers: dict = {}

    def __init__(self, frames):
        self._frames = frames

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        for f in self._frames:
            yield f

    async def aread(self):
        return b""


def sse(*objs):
    import json
    out = []
    for o in objs:
        out.append(b"data: " + json.dumps({"type": "chat:completion", "data": o}).encode() + b"\n\n")
    return out


async def drive(frames):
    """Run stream_completion against canned frames; return (chunks, exception)."""
    from glm2api.zai_client import ZaiClient
    zai = ZaiClient()

    class C:
        def stream(self, *a, **k):
            return FakeResp(frames)

    zai._client = C()
    zai._client_proxy = None
    zai._get_client = lambda: zai._client
    got, exc = [], None
    try:
        async for d in zai.stream_completion(
                token="eyJhbGciOiJIUzI1NiJ9.eyJpZCI6IngifQ.x", model="glm-5.2",
                messages=[{"role": "user", "content": "hi"}],
                enable_thinking=True, reasoning_effort=None, params={},
                captcha_param=None):
            got.append(d)
    except Exception as e:  # noqa: BLE001
        exc = e
    return got, exc


# error mid-answer -> TruncatedStream (this is the "cuts off" bug)
chunks, exc = asyncio.run(drive(sse(
    {"phase": "thinking", "delta_content": "thinking..."},
    {"phase": "answer", "delta_content": "The answer is "},
    {"error": {"code": 500, "detail": "boom"}},
)))
assert isinstance(exc, TruncatedStream), f"expected TruncatedStream, got {exc!r}"
assert exc.partial is True, "answer text had started"
assert len(chunks) == 2, chunks

# error after done:true -> genuinely spurious, ignored
chunks, exc = asyncio.run(drive(sse(
    {"phase": "answer", "delta_content": "done text"},
    {"phase": "done", "done": True},
    {"error": {"code": "INTERNAL_ERROR", "detail": "late noise"}},
)))
assert exc is None, f"post-completion error must be ignored, got {exc!r}"

# stream ends with no done -> TruncatedStream (the "no response" bug)
chunks, exc = asyncio.run(drive(sse(
    {"phase": "answer", "delta_content": "half"},
)))
assert isinstance(exc, TruncatedStream), f"silent hangup must raise, got {exc!r}"
assert "without completing" in str(exc), str(exc)

# error BEFORE any content -> ordinary UpstreamError (still retryable)
chunks, exc = asyncio.run(drive(sse({"error": {"code": 500, "detail": "early"}})))
assert isinstance(exc, UpstreamError) and not isinstance(exc, TruncatedStream), repr(exc)

# a thinking chunk alone must not make a later error "partial"
chunks, exc = asyncio.run(drive(sse(
    {"phase": "thinking", "delta_content": "just reasoning"},
    {"error": {"code": 500, "detail": "boom"}},
)))
assert isinstance(exc, TruncatedStream), repr(exc)
assert exc.partial is False, "no ANSWER text yet — a retry is still safe"

print("truncation: OK (mid-answer, hangup, spurious, and pre-content all handled)")
