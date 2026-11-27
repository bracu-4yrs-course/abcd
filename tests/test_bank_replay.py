"""Bank-replay bench: every emission captured in the tool-call bank research
must parse into a valid tool call through the v11 native tiers.

Runs the FULL raw contents (round 1 + round 2 + retries) through ToolParser
with no sentinels present — the native-dialect scanner must find and parse
each call. Fences, XML, tool_use blocks, flat args, parallel calls, prose.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from glm2api.coding import ToolParser  # noqa: E402

NAMES = {"Bash", "Write", "Read", "Edit", "Grep", "Glob", "TodoWrite",
         "WebFetch", "MultiEdit", "ListDir", "fetch", "read_file", "bash",
         "shell", "python", "glob", "grep", "edit_file", "str_replace",
         "write_file", "create_todo_list", "update_todo_item", "add_todo_item",
         "list_directory", "fetch_url", "TodoWrite"}


def tool_parser():
    return ToolParser(NAMES)


def parse(text):
    p = tool_parser()
    p.feed(text)
    evs = p.consume() + p.flush()
    calls = [(e["name"], json.loads(e["arguments"])) for e in evs
             if e["type"] == "tool_call" and e["name"] != "_tool_parse_error"]
    return calls, evs


def load(path):
    if not os.path.exists(path):
        return []
    out = []
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        if r.get("error") or not (r.get("content") or "").strip():
            continue
        out.append((r.get("id") or f"{r.get('tool')}-{r.get('rep')}", r["content"]))
    return out


TOTAL = PASS = 0
FAILS = []
# no-tool turns (task asked for direct answer / the model declined with an
# explanation) — PASSING means NO call was emitted
NO_TOOL_IDS = {"none-1", "none-2", "ls-3"}
for name, content in (load("research/tool_bank_raw.jsonl")
                       + load("../tool_bank_raw2.jsonl")
                       + load("../tool_bank_raw2b.jsonl")):
    calls, _ = parse(content)
    TOTAL += 1
    if name in NO_TOOL_IDS:
        if calls:
            FAILS.append(f"{name}: no-tool turn emitted calls")
        else:
            PASS += 1
        continue
    if calls:
        PASS += 1
    else:
        FAILS.append(f"{name}: NO call extracted ({content.strip()[:60]!r})")

print(f"bank replay: {PASS}/{TOTAL} pass")
if FAILS:
    print("FAILURES:")
    for f in FAILS:
        print(" -", f)
sys.exit(1 if FAILS else 0)
