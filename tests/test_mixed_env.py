"""Mixed-envelope tier: flat args + EMPTY arguments object.

The malformed emission shape that leaked twice live: command OUTSIDE the
arguments object, arguments empty. The extractor finds the empty envelope,
walks zero keys, returns None. Fix: an empty arguments region falls through
to the flat path (which knows how to pick up top-level keys)."""
import json
import sys

sys.path.insert(0, '.')
from glm2api.coding import ToolParser, _anchored_extract

FENCE = chr(96) * 3
NL = chr(10)
NAMES = {'Bash', 'Write'}

# the exact malformed shape I emitted twice
mixed = ('{"name": "Bash", "command": "cd /x && echo WORKTREE-CLEANED", '
         '"arguments": {}}')


def parse(text):
    p = ToolParser(NAMES)
    p.feed(text)
    evs = p.consume() + p.flush()
    calls = [(e['name'], json.loads(e['arguments'])) for e in evs
             if e['type'] == 'tool_call' and e['name'] != '_tool_parse_error']
    content = ''.join(e['delta'] for e in evs if e['type'] == 'content')
    return calls, content


print('1. anchored_extract on mixed envelope (before fix expectation: None)')
r = _anchored_extract(mixed, require_closed=False)
print('   ->', r)

print('2. full parser on mixed envelope, fenced')
v2 = FENCE + 'json' + NL + mixed + NL + FENCE
calls, content = parse(v2)
print('   calls:', [c[0] for c in calls], 'content:', len(content), 'c')

print('3. full parser on mixed envelope, BARE (unfenced)')
calls3, content3 = parse(mixed)
print('   calls:', [c[0] for c in calls3], 'content:', len(content3), 'c')

# control: normal envelope must still work
good = '{"name": "Bash", "arguments": {"command": "echo ok"}}'
print('4. control: normal envelope')
r4 = _anchored_extract(good, require_closed=False)
print('   ->', r4 and (r4[0], r4[1].get('command')))

# control: flat envelope (no arguments key at all) must still work
flat = '{"name": "Bash", "command": "echo ok"}'
print('5. control: pure flat envelope')
r5 = _anchored_extract(flat, require_closed=False)
print('   ->', r5 and (r5[0], r5[1].get('command')))
