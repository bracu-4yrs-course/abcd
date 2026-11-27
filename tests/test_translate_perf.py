"""Streaming must stay roughly linear in reply length.

The scaffolding stripper (added for web search) originally ran a regex sweep of
the WHOLE answer buffer on every delta, making a long reply O(n^2): ~1ms per
delta at 60k chars, so a long roleplay reply burnt seconds of CPU inside the
translator and felt like the proxy had gone slow.

Guards the fast path: a plain answer (no search, no embedded blocks — the
overwhelming majority) must not pay for the sweep.

Run: PYTHONPATH=. .venv/bin/python tests/test_translate_perf.py
"""
import time

from glm2api.translate import OpenAITranslator


def cost_per_delta(n, chunk="word " * 4):
    tr = OpenAITranslator("glm-5.2", "cid", 1, include_usage=False)
    t0 = time.perf_counter()
    for _ in range(n):
        tr.feed({"phase": "answer", "delta_content": chunk})
    return (time.perf_counter() - t0) / n, len(tr._answer)


small, small_chars = cost_per_delta(200)
large, large_chars = cost_per_delta(3000)
growth = large / small if small else float("inf")

print(f"  {small_chars:>6} chars: {small*1e6:7.1f} us/delta")
print(f"  {large_chars:>6} chars: {large*1e6:7.1f} us/delta   growth={growth:.1f}x")

# O(n^2) showed ~16x growth over this range; linear-ish is < 1x-4x. Threshold is
# deliberately loose so a slow/loaded CI box doesn't flake, while still catching a
# regression to full-buffer scanning (which was ~16x).
assert growth < 8.0, (
    f"per-delta cost grew {growth:.1f}x with buffer size — the O(n^2) full-buffer "
    f"scan is back (expected < 8x)")

# absolute sanity: 3000 deltas of a 60k-char reply must not take seconds
total = large * 3000
assert total < 1.0, f"3000 deltas took {total:.2f}s (was 3.1s when quadratic)"

# the fast path must not change OUTPUT for a plain answer
tr = OpenAITranslator("glm-5.2", "cid", 1, include_usage=False)
for part in ("Hello ", "world", "!"):
    tr.feed({"phase": "answer", "delta_content": part})
assert (tr.aggregate_message().get("content") or "") == "Hello world!", \
    tr.aggregate_message().get("content")

# ...and scaffolding is still stripped when it IS present (slow path still runs)
tr = OpenAITranslator("glm-5.2-search", "cid", 1, include_usage=False)
tr.feed({"phase": "answer", "content": '<glm_block a="1">{"j":1}</glm_block>\n\nHi there.'})
assert (tr.aggregate_message().get("content") or "") == "Hi there.", \
    tr.aggregate_message().get("content")

print(f"translate perf: OK (growth {growth:.1f}x, 3000 deltas in {total*1000:.0f}ms)")
