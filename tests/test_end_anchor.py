"""Permanent regression: raw script values with quote+brace adjacency.

The live v12 leak class (2026-09-05): a Write call whose content value
carries a multi-line script written RAW (f"Bearer {KEY}"})  /  [{}]  ) —
the forward close-of-value heuristic truncates at the first quote+brace
adjacency, the walk dies on script garbage, and the whole call flushes as
content. v12.1's end-anchored retry pins the last value's close to the
region's final quote — an anchor interior noise cannot fake.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from glm2api.coding import ToolParser, _anchored_extract

NL = chr(10)
FENCE = chr(96) * 3

NAMES = {'Write', 'Bash', 'WebFetch'}


def parse(text):
    p = ToolParser(NAMES)
    p.feed(text)
    evs = p.consume() + p.flush()
    calls = [(e['name'], json.loads(e['arguments']))
             for e in evs if e['type'] == 'tool_call'
             and e['name'] != '_tool_parse_error']
    content = ''.join(e['delta'] for e in evs if e['type'] == 'content')
    return calls, content


SCRIPT = (
    '#!/usr/bin/env python3' + NL +
    'import json, time, urllib.request' + NL +
    'req = urllib.request.Request(' + NL +
    '    f"{BASE}/v1/chat/completions",' + NL +
    '    data=json.dumps(body).encode(),' + NL +
    '    headers={"Authorization": f"Bearer {KEY}"})' + NL +
    'd = (ch.get("choices") or [{}])[0].get("delta") or {}' + NL +
    'print(f"stream done {dt:.1f}s")' + NL +
    'if "choices" in body and d.get("x"):' + NL +
    '    print("ok", "y")'
)


def test_write_raw_script_parses():
    call = ('{"name": "Write", "arguments": {"file_path": "/tmp/v.py", '
            '"content": "' + SCRIPT + '"}}')
    emission = FENCE + 'json' + NL + call + NL + FENCE
    calls, content = parse(emission)
    assert calls, 'LEAK: no calls extracted'
    assert calls[0][0] == 'Write'
    assert calls[0][1]['content'] == SCRIPT, 'content truncated'
    assert FENCE not in content, 'fence leaked into content'


def test_anchored_extract_raw_script():
    call = ('{"name": "Write", "arguments": {"file_path": "/tmp/v.py", '
            '"content": "' + SCRIPT + '"}}')
    r = _anchored_extract(call, require_closed=False)
    assert r is not None, 'anchored returned None'
    assert r[0] == 'Write'
    assert r[1]['content'] == SCRIPT, 'content not intact'


def test_two_call_turn_write_then_bash():
    w = ('{"name": "Write", "arguments": {"file_path": "/tmp/v.py", '
         '"content": "' + SCRIPT + '"}}')
    b = '{"name": "Bash", "arguments": {"command": "python /tmp/v.py"}}'
    turn = ('Running the test now.' + NL + FENCE + 'json' + NL + w + NL + FENCE
            + NL + FENCE + 'json' + NL + b + NL + FENCE)
    calls, _ = parse(turn)
    names = [c[0] for c in calls]
    assert names == ['Write', 'Bash'], f'got {names}'


def test_escaped_twin_unchanged():
    esc = (SCRIPT.replace(chr(92), chr(92) * 2)
                .replace(chr(34), chr(92) + chr(34))
                .replace(NL, chr(92) + 'n'))
    call = ('{"name": "Write", "arguments": {"file_path": "/tmp/v.py", '
            '"content": "' + esc + '"}}')
    emission = FENCE + 'json' + NL + call + NL + FENCE
    calls, _ = parse(emission)
    assert calls and calls[0][1]['content'] == SCRIPT


def test_clean_webfetch_unchanged():
    call = ('{"name": "WebFetch", "arguments": {"url": '
            '"https://ai.google.dev/gemini-api/docs/safety-settings", '
            '"prompt": "What HarmBlockThreshold values does the API accept?"}}')
    emission = FENCE + 'json' + NL + call + NL + FENCE
    calls, _ = parse(emission)
    assert calls and calls[0][0] == 'WebFetch'


def test_flat_shape_still_works():
    call = '{"tool": "bash", "command": "grep -nP def /tmp/server.py"}'
    r = _anchored_extract(call, require_closed=False)
    assert r and r[0] == 'bash' and 'grep' in r[1].get('command', '')


def test_streamed_raw_write():
    call = ('{"name": "Write", "arguments": {"file_path": "/tmp/v.py", '
            '"content": "' + SCRIPT + '"}}')
    emission = FENCE + 'json' + NL + call + NL + FENCE
    p = ToolParser(NAMES)
    for k in range(0, len(emission), 37):
        p.feed(emission[k:k + 37])
    evs = p.consume() + p.flush()
    calls = [e['name'] for e in evs if e['type'] == 'tool_call']
    assert calls == ['Write'], calls
