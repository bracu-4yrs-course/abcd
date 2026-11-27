"""End-to-end v10 proof: the exact live-leak heredoc through the full parser.

Case A: the ~60-line heredoc Bash payload shape that leaked raw on tor-egress,
reconstructed with raw newlines + unescaped quotes — must now parse into a
Bash tool_call with the command intact.
Case B: the same shape STREAMED in small deltas.
Case C: v9 regression — the previously-failing single repair cases still pass.
"""
import json
import sys

sys.path.insert(0, __import__('os').path.join(__import__('os').path.dirname(__file__), '..'))
from glm2api.coding import ToolParser, SENTINEL

S = SENTINEL
NL = chr(10)
Q = chr(34)

# ---- Case A: full heredoc shape (the live leak) ---------------------------
cmd = ("cd /c/Users/x/.zcode/workspace/default && python - <<'PYEOF'" + NL
       + "import io" + NL + NL
       + "Q = chr(34)" + NL
       + "BS = chr(92)" + NL
       + "NL = chr(10)" + NL + NL
       + "P = 'tmp/test_block_stream.py'" + NL
       + "src = io.open(P, encoding='utf-8').read()" + NL
       + "src = src.replace(\"old quoted bit\", \"new bit\")" + NL
       + "src2 = io.open('tmp/test_native_tools.py', encoding='utf-8').read()" + NL
       + "src2 = src2.replace(\"from glm2api.native_tools import x\"," + NL
       + " \"from glm2api.native_tools import y\")" + NL
       + "io.open(P, 'w', encoding='utf-8', newline='').write(src)" + NL
       + "print('test fixed')" + NL
       + "PYEOF" + NL
       + "cd glm2api && python ../tmp/test_native_tools.py 2>&1 | tail -4")

malformed = ('{"name": "Bash", "arguments": {"command": "' + cmd + '"}}')
payload = S + NL + malformed + NL + S

p = ToolParser({"Bash"})
p.feed(payload)
events = p.consume() + p.flush()
calls = [e for e in events if e["type"] == "tool_call"]
leaked = "".join(e["delta"] for e in events if e["type"] == "content")
assert len(calls) == 1, f"expected 1 call, got {len(calls)}, leaked={leaked[:80]!r}"
assert calls[0]["name"] == "Bash"
args = json.loads(calls[0]["arguments"])
assert args["command"] == cmd, "command content altered"
assert S not in leaked, "sentinel leaked into content"
print(f"A. live-leak heredoc through full parser: PASS ({len(cmd)}-char command intact)")

# ---- Case B: same payload, streamed in 40-char deltas ---------------------
p2 = ToolParser({"Bash"})
for k in range(0, len(payload), 40):
    p2.feed(payload[k:k + 40])
events2 = p2.consume() + p2.flush()
calls2 = [e for e in events2 if e["type"] == "tool_call"]
leaked2 = "".join(e["delta"] for e in events2 if e["type"] == "content")
assert len(calls2) == 1, f"streamed: got {len(calls2)} calls"
args2 = json.loads(calls2[0]["arguments"])
assert args2["command"] == cmd
assert S not in leaked2
print("B. streamed heredoc (40-char deltas): PASS")

# ---- Case C: multi-call + prose around sentinels ---------------------------
msg = "I will read then run.\n" + S + NL + json.dumps(
    {"name": "Read", "arguments": {"file_path": "/tmp/a.md"}}) + NL + S + "\ndone.\n" + S + NL + json.dumps(
    {"name": "Bash", "arguments": {"command": "ls && echo ok"}}) + NL + S
p3 = ToolParser({"Read", "Bash"})
p3.feed(msg)
events3 = p3.consume() + p3.flush()
calls3 = [e["name"] for e in events3 if e["type"] == "tool_call"]
assert calls3 == ["Read", "Bash"], calls3
print("C. multi-call + surrounding prose: PASS")

print("ALL-E2E-V10-PASS")
