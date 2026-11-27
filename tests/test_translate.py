"""Validate the SSE translator against the REAL captured chat.z.ai stream
(prompt "hey" -> GLM answer), confirming thinking->reasoning_content,
answer->content, usage capture, and finish handling."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from glm2api.translate import OpenAITranslator

# Real inner `chat:completion` data objects captured from a successful request.
CAPTURED = [
    {"delta_content": "Let me consider how to", "phase": "thinking"},
    {"delta_content": " respond to this greeting.", "phase": "thinking"},
    {"delta_content": "Hey there! I'm", "phase": "answer"},
    {"delta_content": " GLM, trained by", "phase": "answer"},
    {"delta_content": " Z.ai. How can", "phase": "answer"},
    {"delta_content": " I assist you today?", "phase": "answer"},
    {"phase": "other", "usage": {"prompt_tokens": 13, "completion_tokens": 226,
                                 "total_tokens": 239, "prompt_tokens_details": {}}},
    {"delta_content": ".", "phase": "answer"},
    {"phase": "done", "done": True},
]


def test_streaming():
    t = OpenAITranslator("glm-5.2", "chatcmpl-x", 1, include_usage=True)
    chunks = []
    for inner in CAPTURED:
        chunks.extend(t.feed(inner))

    deltas = [c["choices"][0]["delta"] for c in chunks]
    # first emitted chunk carries the assistant role
    assert deltas[0].get("role") == "assistant", deltas[0]
    reasoning = "".join(d.get("reasoning_content", "") for d in deltas)
    content = "".join(d.get("content", "") for d in deltas)
    assert reasoning == "Let me consider how to respond to this greeting.", reasoning
    assert content == "Hey there! I'm GLM, trained by Z.ai. How can I assist you today?.", content

    final = chunks[-1]
    assert final["choices"][0]["finish_reason"] == "stop"
    assert final["usage"]["total_tokens"] == 239
    print("streaming OK | reasoning:", reasoning[:30], "... | content:", content[:30], "...")


def test_non_streaming():
    t = OpenAITranslator("glm-5.2", "chatcmpl-y", 1, include_usage=True)
    for inner in CAPTURED:
        t.feed(inner)
    obj = t.completion_object()
    msg = obj["choices"][0]["message"]
    assert msg["role"] == "assistant"
    assert msg["content"].startswith("Hey there! I'm GLM")
    assert msg["reasoning_content"].startswith("Let me consider")
    assert obj["choices"][0]["finish_reason"] == "stop"
    assert obj["usage"]["completion_tokens"] == 226
    print("non-streaming OK | content:", msg["content"])


# Exact glm-4.7 "what is 2+2?" capture: answer split across a delta then an
# edit_content splice carrying phase "other", plus a benign trailing error.
PROOF_2PLUS2 = [
    {"delta_content": "2", "phase": "answer"},
    {"phase": "other", "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19}},
    {"edit_index": 1, "edit_content": " + 2 = 4", "phase": "other"},
    {"phase": "done", "done": True},
    {"content": "", "done": True, "error": {"code": "INTERNAL_ERROR", "detail": "Oops"}},
]


def test_edit_content_splice():
    t = OpenAITranslator("glm-4.7", "chatcmpl-z", 1, include_usage=True)
    chunks = []
    for inner in PROOF_2PLUS2:
        chunks.extend(t.feed(inner))
    streamed = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert streamed == "2 + 2 = 4", repr(streamed)
    assert t.completion_object()["choices"][0]["message"]["content"] == "2 + 2 = 4"
    # trailing INTERNAL_ERROR must NOT wipe the answer
    assert t.usage["total_tokens"] == 19
    print("edit_content splice OK | reconstructed:", streamed)


def test_legacy_details_reasoning():
    """glm-4.7 legacy mode: reasoning wrapped in <details type=reasoning> inside a
    single buffer, flipped done=false->true via a cross-phase edit_index splice.
    The <details> markup must NOT leak into OpenAI content."""
    pre = '<details type="reasoning" done="false">\n> \n> The user asks 2+2. The answer is 4.'
    idx = pre.index('false">')
    edit = 'true">' + pre[idx + len('false">'):] + "\n</details>\nTwo plus two equals four."
    seq = [
        {"phase": "thinking", "delta_content": pre[:40]},
        {"phase": "thinking", "delta_content": pre[40:]},
        {"phase": "answer", "edit_content": edit, "edit_index": idx},
        {"phase": "done", "done": True},
    ]
    t = OpenAITranslator("glm-4.7", "chatcmpl-l", 1, include_usage=True)
    chunks = []
    for inner in seq:
        chunks.extend(t.feed(inner))
    content = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    reasoning = "".join(c["choices"][0]["delta"].get("reasoning_content", "") for c in chunks)
    assert content == "Two plus two equals four.", repr(content)
    assert "The user asks 2+2" in reasoning, repr(reasoning)
    assert "<details" not in content and "</details>" not in content, repr(content)
    msg = t.completion_object()["choices"][0]["message"]
    assert msg["content"] == "Two plus two equals four."
    assert "The user asks 2+2" in msg["reasoning_content"]
    print("legacy <details> OK | content:", msg["content"], "| reasoning:", msg["reasoning_content"][:35])


if __name__ == "__main__":
    test_streaming()
    test_non_streaming()
    test_edit_content_splice()
    test_legacy_details_reasoning()
    print("\nALL TRANSLATE TESTS PASSED")
