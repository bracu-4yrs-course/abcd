"""Repro: TWO JSON objects in ONE fence (the other session's shape)."""
import json
import sys

sys.path.insert(0, '.')
from glm2api.coding import ToolParser

FENCE = chr(96) * 3
NL = chr(10)
NAMES = {'Bash', 'Read'}
Q = chr(34)

# compact command preserving the failing structure: escaped quotes +
# single-quoted curl payload with inner escaped quotes + double-close tail
CMD = (
    'K="AQ.KEY123"; '
    'curl -s -X POST "https://generativelanguage.googleapis.com/v1beta/'
    'models/gemini-2.5-flash:generateContent" '
    '-H "x-goog-api-key: $K" '
    '-d \'{"contents":[{"role":"user","parts":[{"text":"OK"}]}]}'
    '\'; head -c 400 /tmp/ai.json'
)

bash_call = json.dumps({"name": "Bash", "arguments": {"command": CMD}},
                       ensure_ascii=False)
read_call = json.dumps({"name": "Read", "arguments": {
    "file_path": "C:/x/pools.go", "limit": 50, "offset": 262}},
    ensure_ascii=False)

single_fence = FENCE + 'json' + NL + bash_call + NL + NL + read_call + NL + FENCE
two_fences = (FENCE + 'json' + NL + bash_call + NL + FENCE + NL
              + FENCE + 'json' + NL + read_call + NL + FENCE)


def parse(text, chunk=None):
    p = ToolParser(NAMES)
    if chunk:
        for k in range(0, len(text), chunk):
            p.feed(text[k:k + chunk])
    else:
        p.feed(text)
    evs = p.consume() + p.flush()
    calls = [(e['name'], e['arguments']) for e in evs
             if e['type'] == 'tool_call' and e['name'] != '_tool_parse_error']
    content = ''.join(e['delta'] for e in evs if e['type'] == 'content')
    return calls, content


print('1. two objects in ONE fence:')
calls, content = parse(single_fence)
print('   calls:', [c[0] for c in calls], '| leaked:', len(content), 'c')
if calls:
    print('   cmd intact:', json.loads(calls[0][1]).get('command') == CMD)

print('2. same, streamed 40c:')
calls2, content2 = parse(single_fence, chunk=40)
print('   calls:', [c[0] for c in calls2], '| leaked:', len(content2), 'c')

print('3. control, two fences:')
calls3, content3 = parse(two_fences)
print('   calls:', [c[0] for c in calls3], '| leaked:', len(content3), 'c')

print('4. prose + single-fence pair:')
calls4, content4 = parse('Testing now.' + NL + single_fence + NL + 'Done.')
print('   calls:', [c[0] for c in calls4], '| leaked:', len(content4), 'c')
print('REPRO-DONE')
