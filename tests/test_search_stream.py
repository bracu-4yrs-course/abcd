"""Web-search responses must yield clean prose, not upstream's tool transcript.

Captured from a real glm-5.2 search completion. The shape that broke us:

  * the tool transcript and the prose share ONE buffer, addressed by absolute
    ``edit_index`` across phases — including phase "tool_call";
  * those "tool_call" events carry TEXT, not delta_name/delta_arguments, so
    routing them to the function-call handler both invented empty tool_calls and
    skipped their splices, desynchronising every later index;
  * the result: a 5KB ``<glm_block>`` JSON blob surfaced as ``content`` and the
    actual answer was lost.

Run: PYTHONPATH=. .venv/bin/python tests/test_search_stream.py
"""
import json
import pathlib

from glm2api.translate import OpenAITranslator, strip_display_blocks

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "search_stream.json"
EVENTS = json.loads(FIXTURE.read_text(encoding="utf-8"))


def replay():
    """Feed the fixture; return (streamed_content, aggregated_message)."""
    tr = OpenAITranslator("glm-5.2-search", "cid", 1, include_usage=False)
    streamed = []
    for ev in EVENTS:
        for chunk in tr.feed(ev):
            delta = chunk["choices"][0]["delta"]
            if "content" in delta:
                streamed.append(delta["content"])
    return "".join(streamed), tr.aggregate_message()


stream, msg = replay()
content = msg.get("content") or ""

# ---- the answer survives ---------------------------------------------------
assert content, "search answer came back EMPTY"
assert "Argentina" in content, f"prose missing from content: {content[:200]!r}"

# ---- upstream scaffolding never reaches the caller -------------------------
for bad in ("<glm_block", "</glm_block>", "search_result", "tool_call_name"):
    assert bad not in content, f"{bad!r} leaked into content: {content[:200]!r}"
    assert bad not in stream, f"{bad!r} leaked into the STREAM: {stream[:200]!r}"
assert "【" not in content and "】" not in content, f"citation chip left in: {content!r}"
# a chip split across events must not escape as a fragment either
assert "【" not in stream, f"partial citation chip streamed: {stream!r}"

# ---- streaming and non-streaming must agree -------------------------------
assert stream.strip() == content.strip(), (
    f"stream/final mismatch:\n stream={stream!r}\n final ={content!r}")

# ---- text-only tool_call events are NOT function calls --------------------
assert not msg.get("tool_calls"), (
    f"search transcript invented {len(msg.get('tool_calls') or [])} bogus tool_calls")

# ---- the stripper itself ---------------------------------------------------
assert strip_display_blocks('<glm_block x="1">{"a":1}</glm_block>\n\nHi') == "Hi"
assert strip_display_blocks("Hi【turn0search3】") == "Hi"
assert strip_display_blocks("Hi 【turn") == "Hi", "unterminated chip must be dropped"
assert strip_display_blocks('<glm_block a="b">{"unterminated": ') == "", \
    "an unclosed block mid-stream must be fully suppressed"
assert strip_display_blocks("plain text") == "plain text"
assert strip_display_blocks("") == ""
# a genuine function call still works (delta_name/delta_arguments present)
tr = OpenAITranslator("glm-5.2", "cid", 1, include_usage=False)
tr.feed({"phase": "tool_call", "delta_name": "get_weather", "delta_arguments": '{"c":"NY"}',
         "metadata": {"tool_call_id": "call_1"}})
real = tr.aggregate_message()
assert real.get("tool_calls"), "a REAL function call must still produce tool_calls"
assert real["tool_calls"][0]["function"]["name"] == "get_weather", real["tool_calls"]

print(f"search stream: OK (content={content[:60]!r}…)")


# ---------------------------------------------------------------------------
# Search + THINKING is a different shape again: upstream interleaves one or more
# <details type="reasoning"> blocks into the SAME display buffer as the prose.
# Legacy mode doesn't engage (the first text event is a <glm_block>), and
# rumination re-searches — so several blocks can appear. All of them belong in
# reasoning_content, none in content.
# ---------------------------------------------------------------------------
COMBINED = (
    '<glm_block tool_call_name="search">{"data":{"browser":{"search_result":[]}}}</glm_block>\n\n'
    '<details type="reasoning" done="true">\n> The results did not show it. Check Wikipedia.\n</details>\n\n\n\n'
    '<details type="reasoning" done="true">\n> Confirmed on Wikipedia.\n</details>\n\n'
    'Argentina won the 2022 FIFA World Cup.【turn0search1】'
)

tr2 = OpenAITranslator("glm-5.2-max-search", "cid", 1, include_usage=False)
tr2.feed({"phase": "answer", "content": COMBINED})
tr2.feed({"phase": "done", "done": True})
m2 = tr2.aggregate_message()
c2 = m2.get("content") or ""
r2 = m2.get("reasoning_content") or ""

assert c2 == "Argentina won the 2022 FIFA World Cup.", f"content not clean: {c2!r}"
for bad in ("<details", "<glm_block", "【"):
    assert bad not in c2, f"{bad!r} leaked into content: {c2!r}"
# EVERY reasoning pass must survive — dropping later blocks silently loses
# the model's actual chain of thought.
assert "Check Wikipedia" in r2, f"first reasoning pass missing: {r2!r}"
assert "Confirmed on Wikipedia" in r2, f"second reasoning pass LOST: {r2!r}"

# a single reasoning block (no search) must still split the classic way
tr3 = OpenAITranslator("glm-5.2", "cid", 1, include_usage=False)
tr3.feed({"phase": "answer",
          "content": '<details type="reasoning" done="true">\n> Thinking.\n</details>\nDone.'})
m3 = tr3.aggregate_message()
assert (m3.get("content") or "") == "Done.", m3.get("content")
assert "Thinking." in (m3.get("reasoning_content") or ""), m3.get("reasoning_content")

print(f"search+thinking: OK ({len(r2)} reasoning chars, content={c2[:40]!r})")

