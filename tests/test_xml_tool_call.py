"""Offline ToolParser coverage for every emission format seen in the wild.

Run: python tests/test_xml_tool_call.py
"""
import json
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from glm2api.coding import ToolParser

NAMES = {"Read", "Bash", "TodoWrite"}
ok = True


def run(text, chunk=7, label=""):
    global ok
    p = ToolParser(NAMES)
    evs = []
    for i in range(0, len(text), chunk):
        p.feed(text[i:i + chunk])
        evs += p.consume()
    evs += p.flush()
    print(f"{label}:", evs)
    return evs


def check(label, cond):
    global ok
    print(("PASS" if cond else "FAIL"), "-", label)
    if not cond:
        ok = False


# T1: the exact GLM-5.2 leak captured live (XML tag + stray </arg_value>)
t1 = ("I'll read the file src/app.py first.<tool_call>\n"
      'Read file_path="C:\\Users\\demo\\app\\src\\app.py"</arg_value></tool_call>')
evs = run(t1, label="T1")
check("T1 emits Read call", any(
    e["type"] == "tool_call" and e["name"] == "Read"
    and json.loads(e["arguments"])["file_path"] == "C:\\Users\\demo\\app\\src\\app.py" for e in evs))
check("T1 no tag leak in content", "<tool_call>" not in "".join(
    e.get("delta", "") for e in evs if e["type"] == "content"))

# T2: clean inline JSON
evs = run('Sure.{"name": "Bash", "arguments": {"command": "ls"}}', label="T2")
check("T2 emits Bash call", any(
    e["type"] == "tool_call" and e["name"] == "Bash" for e in evs))

# T3: GLM-4 special-token section carrying a JSON array
t3 = ('Plan.<|tool_calls_section_begin|>'
      '[{"name": "TodoWrite", "arguments": {"todos": []}}]'
      "<|tool_calls_section_end|>")
evs = run(t3, label="T3")
check("T3 emits TodoWrite call", any(
    e["type"] == "tool_call" and e["name"] == "TodoWrite" for e in evs))

# T4: fenced json
evs = run('Here:\n```json\n{"name": "Read", "arguments": {"file_path": "a.py"}}\n```', label="T4")
check("T4 emits Read call", any(
    e["type"] == "tool_call" and e["name"] == "Read" for e in evs))

# T5: prose braces then a real call
evs = run('The set {1,2} then {"name": "Bash", "arguments": {"command": "pwd"}}', label="T5")
_t5text = "".join(e.get("delta", "") for e in evs if e["type"] == "content")
check("T5 prose flushed", "The set {1,2} then " in _t5text)
check("T5 emits Bash call", any(
    e["type"] == "tool_call" and e["name"] == "Bash" for e in evs))

# T6: unknown tool in tag -> flushed as content, no crash
evs = run('Hmm <tool_call>NotExist x="1"</tool_call>', label="T6")
check("T6 flushed as content", any(
    e["type"] == "content" and "<tool_call>" in e["delta"] for e in evs))
check("T6 no call emitted", not any(e["type"] == "tool_call" for e in evs))

# T7: plain text, no calls
evs = run('Just a final answer with {braces and "quotes"}.', label="T7")
check("T7 all content", all(e["type"] == "content" for e in evs))

# T8: unbalanced prose brace + later xml tag (json->xml mode switch)
evs = run('costs { about 5 <tool_call>Read file_path="x.py"</tool_call>', label="T8")
check("T8 emits Read call", any(
    e["type"] == "tool_call" and e["name"] == "Read" for e in evs))
check("T8 no leak", "<tool_call>" not in "".join(
    e.get("delta", "") for e in evs if e["type"] == "content"))

# T9: tag split across chunks mid-token
p = ToolParser(NAMES)
evs = []
for piece in ["ans <to", "ol_call>Bas", 'h command="l', 's"</tool_c', "all>"]:
    p.feed(piece)
    evs += p.consume()
evs += p.flush()
print("T9:", evs)
check("T9 emits Bash call", any(
    e["type"] == "tool_call" and e["name"] == "Bash"
    and json.loads(e["arguments"]) == {"command": "ls"} for e in evs))

# T10: tag with attributes on the opening tag
evs = run('<tool_call type="function">Read file_path="z.py"</tool_call>', label="T10")
check("T10 emits Read call", any(
    e["type"] == "tool_call" and e["name"] == "Read" for e in evs))


# ---------------------------------------------------------------------------
# v7 sentinel protocol
# ---------------------------------------------------------------------------
from glm2api.coding import SENTINEL


def sent_call(name, args):
    return f"{SENTINEL}\n{json.dumps({'name': name, 'arguments': args})}\n{SENTINEL}"


# S1: basic sentinel call
evs = run("Let me read it.\n" + sent_call("Read", {"file_path": "a.py"}), label="S1")
check("S1 emits Read call", any(
    e["type"] == "tool_call" and e["name"] == "Read"
    and json.loads(e["arguments"]) == {"file_path": "a.py"} for e in evs))
check("S1 intro text kept", "Let me read it." in "".join(
    e.get("delta", "") for e in evs if e["type"] == "content"))
check("S1 no sentinel leak", SENTINEL not in "".join(
    e.get("delta", "") for e in evs if e["type"] == "content"))

# S2: malformed JSON — unescaped inner quotes (the live GLM-5.3 leak shape);
# the repair pass must fix it into a real call
bad = ('{"name": "Bash", "arguments": {"command": "cd "C:\\\\Users\\\\demo" && ls"}}')
# the model actually emits single backslashes too — test that as well
bad2 = '{"name": "Read", "arguments": {"file_path": "C:\\Users\\x\\y.py"}}'
evs = run(f"{SENTINEL}\n{bad}\n{SENTINEL}", label="S2")
_s2 = [e for e in evs if e["type"] == "tool_call"]
check("S2 repaired Bash call", any(
    e["name"] == "Bash" and "cd " in json.loads(e["arguments"])["command"] for e in _s2))
evs = run(f"{SENTINEL}\n{bad2}\n{SENTINEL}", label="S2b")
_s2b = [e for e in evs if e["type"] == "tool_call"]
check("S2b emits Read call", any(e["name"] == "Read" for e in _s2b))

# S3: two sentinel blocks -> two calls, mid text suppressed after first
t3 = (sent_call("Read", {"file_path": "x"}) + "\nmid text\n"
      + sent_call("Bash", {"command": "ls"}))
evs = run(t3, label="S3")
_s3 = [e for e in evs if e["type"] == "tool_call"]
check("S3 two calls", len(_s3) == 2 and _s3[0]["name"] == "Read" and _s3[1]["name"] == "Bash")
check("S3 mid text suppressed", "mid text" not in "".join(
    e.get("delta", "") for e in evs if e["type"] == "content"))

# S4: total garbage payload -> synthetic _tool_parse_error call (loop survives)
evs = run(f"{SENTINEL}\n??? total garbage ???\n{SENTINEL}", label="S4")
_s4 = [e for e in evs if e["type"] == "tool_call"]
check("S4 synthetic error call", len(_s4) == 1 and _s4[0]["name"] == "_tool_parse_error"
      and "garbage" in json.loads(_s4[0]["arguments"])["raw"])

# S5: <arg_key> style payload (the live GLM-5.2 leak shape)
s5 = f'{SENTINEL}\n<tool_call>Read<arg_key>file_path</arg_key> "C:/x/y.py"</tool_call>\n{SENTINEL}'
evs = run(s5, label="S5")
_s5 = [e for e in evs if e["type"] == "tool_call"]
check("S5 arg_key parsed", any(
    e["name"] == "Read" and json.loads(e["arguments"]).get("file_path") for e in _s5))

# S6: sentinel split across tiny chunks (partial-marker withholding)
p = ToolParser(NAMES)
evs = []
full = "Note. " + sent_call("Bash", {"command": "pwd"})
for ch in full:  # ONE character at a time — harshest streaming test
    p.feed(ch)
    evs += p.consume()
evs += p.flush()
check("S6 char-by-char call", any(
    e["type"] == "tool_call" and e["name"] == "Bash"
    and json.loads(e["arguments"]) == {"command": "pwd"} for e in evs))
check("S6 no leak", SENTINEL not in "".join(
    e.get("delta", "") for e in evs if e["type"] == "content"))

# S7: XML array section inside sentinels
s7 = f'{SENTINEL}\n<|tool_calls_section_begin|>[{{"name": "TodoWrite", "arguments": {{"todos": []}}}}]<|tool_calls_section_end|>\n{SENTINEL}'
evs = run(s7, label="S7")
check("S7 xml-in-sentinel", any(
    e["type"] == "tool_call" and e["name"] == "TodoWrite" for e in evs))

# S8: unclosed sentinel at stream end -> partial payload flushed as content
# (the opening marker itself is elided — it was consumed on entry)
evs = run(f"Answer: {SENTINEL}\n" + '{"name": "Read", "arg', label="S8")
_s8text = "".join(e.get("delta", "") for e in evs if e["type"] == "content")
check("S8 unclosed payload flushed", '"name": "Read", "arg' in _s8text)
check("S8 no phantom call", not any(e["type"] == "tool_call" for e in evs))

# S9: text-only turn ENDING on an announced action -> _no_tool_call nudge
evs = run("Now I'll create the task list summarizing the steps.", label="S9")
_s9 = [e for e in evs if e["type"] == "tool_call"]
check("S9 nudge emitted", len(_s9) == 1 and _s9[0]["name"] == "_no_tool_call"
      and "task list" in json.loads(_s9[0]["arguments"])["you_said"])
check("S9 text still delivered", "task list" in "".join(
    e.get("delta", "") for e in evs if e["type"] == "content"))

# S10: a genuine final answer -> NO nudge (loop may end)
evs = run("The file src/app.py has 8 lines. It imports json and os.", label="S10")
check("S10 no nudge on final answer", not any(e["type"] == "tool_call" for e in evs))

# S11: no tools registered -> never nudge (cd: mode off)
p = ToolParser(None)
evs = []
for i in range(0, len("Now I'll do the thing."), 5):
    p.feed("Now I'll do the thing."[i:i+5])
    evs += p.consume()
evs += p.flush()
check("S11 no nudge without registered tools", not any(
    e["type"] == "tool_call" for e in evs))

print("ALL OK" if ok else "FAILURES PRESENT")
sys.exit(0 if ok else 1)
