# Parser sentinel handling: inner markers in JSON strings, case drift, prose braces.
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from glm2api.coding import ToolParser

PARAMS = {"Read": {"file_path", "limit", "offset"}, "Bash": {"command", "timeout", "description"}, "Write": {"file_path", "content"}}
NAMES = set(PARAMS.keys())
S = chr(60)*3 + 'GLM_TOOL' + chr(62)*3
FAIL = 0

def run(name, text, feed_all=True):
    global FAIL
    p = ToolParser(NAMES, param_map=PARAMS)
    if feed_all:
        p.feed(text)
        evs = p.consume() + p.flush()
    else:
        evs = []
        for ch in text:
            p.feed(ch)
            evs += p.consume()
        evs += p.flush()
    calls = [e for e in evs if e["type"] == "tool_call"]
    content = "".join(e["delta"] for e in evs if e["type"] == "content")
    ok = "OK " if calls else "MISS"
    print("%-44s -> %s %d call(s)" % (name, ok, len(calls)))
    for c in calls:
        print("    name=%s args=%s" % (c["name"], c["arguments"][:140]))
    if chr(60)*3 in content:
        print("    LEAK! raw marker in content: %r" % content[:120])
        FAIL += 1
    return calls

# THE NEW FIX: sentinel INSIDE a JSON string value (model writing parser tests)
# The Write args contain a literal marker -> first 'closing' marker is inner.
inner = 'assert ' + S + ' in content'
import json as _j
payload = _j.dumps({"name": "Write", "arguments": {"file_path": "/t.py", "content": inner}})
c = run("sentinel inside JSON string (batch)", S + '\n' + payload + '\n' + S)
assert c and c[0]["name"] == "Write", "case A failed"

# same, streamed char-by-char
c = run("sentinel inside JSON string (streamed)", S + '\n' + payload + '\n' + S, feed_all=False)
assert c and c[0]["name"] == "Write", "case B failed"

# two sentinels inside content
double = 'x = ' + S + ' + ' + S
payload2 = _j.dumps({"name": "Write", "arguments": {"file_path": "/t2.py", "content": double}})
c = run("two sentinels inside JSON string", S + '\n' + payload2 + '\n' + S)
assert c and c[0]["name"] == "Write", "case C failed"

# regression: normal single-line call still parses
c = run("normal call regression", S + '\n{"name": "Bash", "arguments": {"command": "git status"}}\n' + S)
assert c and c[0]["name"] == "Bash", "case D failed"

# regression: two parallel calls
c = run("two parallel calls", S + '\n{"name": "Read", "arguments": {"file_path": "/a"}}\n' + S + '\n' + S + '\n{"name": "Bash", "arguments": {"command": "ls"}}\n' + S)
assert len(c) == 2, "case E failed: got %d" % len(c)

# regression: lowercase sentinels
c = run("lowercase sentinels", S.lower() + '\n{"name": "Bash", "arguments": {"command": "pwd"}}\n' + S.lower())
assert c and c[0]["name"] == "Bash", "case F failed"

# regression: prose brace before sentinel
c = run("prose brace before sentinel", 'plan {TODO} then ' + S + '\n{"name": "Bash", "arguments": {"command": "pwd"}}\n' + S)
assert c and c[0]["name"] == "Bash", "case G failed"

# regression: camelCase param
c = run("camelCase filePath", S + '\n{"name": "Read", "arguments": {"filePath": "/a/b.py"}}\n' + S)
assert c and 'file_path' in c[0]["arguments"], "case H failed"

# regression: truncated (no closing marker)
c = run("truncated: no closer", 'text ' + S + '\n{"name": "Read", "arguments": {"file_path": "/a/b.py"}}')
assert c and c[0]["name"] == "Read", "case I failed"

# ---- v9 additions: batch, many-markers, repair, flush recovery ----------------

# batch of 4 parallel calls in ONE chunk (old range(6) loop dropped the 4th)
batch = "\n".join(
    S + '\n{"name": "Bash", "arguments": {"command": "echo %d"}}\n' % i + S
    for i in (1, 2, 3, 4))
c = run("batch of 4 parallel calls", batch)
assert len(c) == 4, "case J failed: got %d" % len(c)

# batch of 10 — safety valve far above any real batch
batch10 = "\n".join(
    S + '\n{"name": "Bash", "arguments": {"command": "echo %d"}}\n' % i + S
    for i in range(10))
c = run("batch of 10 parallel calls", batch10)
assert len(c) == 10, "case K failed: got %d" % len(c)

# SIX inner markers in a JSON string value (old 5-cut window missed the closer)
many = " ".join([S] * 6)
payload3 = _j.dumps({"name": "Write", "arguments": {"file_path": "/t3.py", "content": many}})
c = run("six inner markers in value", S + '\n' + payload3 + '\n' + S)
assert c and c[0]["name"] == "Write", "case L failed"
assert _j.loads(c[0]["arguments"])["content"] == many, "case L content mangled"

# unescaped quote immediately before a comma inside a string value
bad = '{"name": "Bash", "arguments": {"command": "echo "hello", world"}}'
c = run("unescaped quote before comma", S + '\n' + bad + '\n' + S)
assert c and c[0]["name"] == "Bash", "case M failed"
assert "hello" in _j.loads(c[0]["arguments"])["command"], "case M repair wrong"

# stream truncated mid-payload at stream end -> _tool_parse_error, not content
c = run("truncated mid-payload (flush)", S + '\n{"name": "Bash", "arguments": {"command": "git stat')
assert c and c[0]["name"] == "_tool_parse_error", "case N failed"

# batch where the LAST call is truncated: earlier calls must survive, no noise
mixed = (S + '\n{"name": "Bash", "arguments": {"command": "echo ok"}}\n' + S
          + '\n' + S + '\n{"name": "Bash", "arguments": {"command": "echo never"')
c = run("truncated after complete call", mixed)
assert len(c) == 1 and _j.loads(c[0]["arguments"])["command"] == "echo ok", "case O failed"

print()
if FAIL:
    print("FAILURES:", FAIL)
    sys.exit(1)
print("ALL 15 CASES PASS — sentinel-in-JSON fix works, no regressions, no leaks")
