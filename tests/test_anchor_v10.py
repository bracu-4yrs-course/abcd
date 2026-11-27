"""Full test battery for the v10 anchored extractor (run from repo root)."""
import json
import sys

sys.path.insert(0, __import__('os').path.join(__import__('os').path.dirname(__file__), '..'))
from glm2api.coding import _anchored_extract, SENTINEL

S = SENTINEL
NL = chr(10)
Q = chr(34)
BS = chr(92)

# 1. THE heredoc glitch: raw newlines + unescaped quotes + backslashes
cmd = ("cd /c/Users/x && python - <<'PYEOF'" + NL
       + "import io" + NL
       + 'src = io.open(P, encoding="utf-8").read()' + NL
       + "src = src.replace(" + Q + "from x import y" + Q + "," + NL
       + " " + Q + "from x import z" + Q + ")" + NL
       + "PYEOF" + NL
       + "cd glm2api && python ../tmp/t.py | tail -4")
body = '{"name": "Bash", "arguments": {"command": "' + cmd + '"}}'
r = _anchored_extract(body, require_closed=False)
assert r is not None, 'heredoc: extract returned None'
name, args = r
assert name == 'Bash'
assert args['command'] == cmd, f'content mismatch: {args["command"][:80]!r}'
print('1. heredoc raw newlines+quotes: PASS (command intact,', len(args['command']), 'chars)')

# 2. multi-arg Write with raw newlines in content
content = 'line1' + NL + 'print("hi")' + NL
body2 = ('{"name": "Write", "arguments": {"file_path": "C:/tmp/out.py", '
         + '"content": "' + content + '"}}')
r2 = _anchored_extract(body2, require_closed=False)
assert r2 and r2[0] == 'Write' and r2[1]['file_path'] == 'C:/tmp/out.py'
assert r2[1]['content'] == content
print('2. multi-arg Write raw newlines: PASS')

# 3. properly escaped payload passthrough
good = json.dumps({'name': 'Bash', 'arguments': {'command': "echo 'hi' | grep 'x'"}})
r3 = _anchored_extract(good, require_closed=False)
assert r3 and r3[1]['command'] == "echo 'hi' | grep 'x'"
print('3. valid escaped JSON passthrough: PASS')

# 4. truncated stream (flush path) rejected
trunc = '{"name": "Bash", "arguments": {"command": "cd /x && pyth'
r4 = _anchored_extract(trunc, require_closed=True)
assert r4 is None, 'truncated payload must not parse'
print('4. truncation rejected on flush path: PASS')

# 5. python-dict style single quotes + trailing comma
body5 = "{'name': 'Read', 'arguments': {'file_path': '/tmp/x.md',}}"
r5 = _anchored_extract(body5, require_closed=False)
assert r5 and r5[0] == 'Read' and r5[1]['file_path'] == '/tmp/x.md', r5
print('5. python-dict single quotes: PASS')

# 6. embedded quote-comma trap
cmd6 = 'echo "a, true" > out.txt'
body6 = json.dumps({'name': 'Bash', 'arguments': {'command': cmd6}})
r6 = _anchored_extract(body6, require_closed=False)
assert r6 and r6[1]['command'] == cmd6, r6
print('6. quote-comma trap: PASS')

# 7. bare number/bool/null
body7 = '{"name": "X", "arguments": {"timeout": 120, "danger": true, "note": null}}'
r7 = _anchored_extract(body7, require_closed=False)
assert r7 and r7[1]['timeout'] == 120 and r7[1]['danger'] is True and r7[1]['note'] is None
print('7. bare number/bool/null: PASS')

# 8. the EXACT live-leak shape: cmd contains Q + comma + 'true' patterns
cmd8 = ('python -c "import json; d = {\"a\": 1}; print(json.dumps(d))" '
        + '&& echo "done, see log" | tee out.txt')
body8 = '{"name": "Bash", "arguments": {"command": "' + cmd8 + '"}}'
r8 = _anchored_extract(body8, require_closed=False)
assert r8 and r8[1]['command'] == cmd8, (r8, cmd8)
print('8. nested python -c quotes+commas: PASS')

print('ALL-ANCHOR-TESTS-PASS')
