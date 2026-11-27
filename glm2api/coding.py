"""Client-side tool-calling bridge activated by the ``cd:`` model-id prefix.

Gate::

    cd:glm-5.3-max          → coding mode active, tools compiled into prompt
    glm-5.3-max              → normal chat, zero overhead

Architecture
  * The model is instructed to emit tool calls as a single JSON line of the
    shape ``{"name":"<n>","arguments":{...}}`` — the format GLM-5.x already
    produces naturally when asked to call functions (verified by the tool
    probe).
  * The answer stream is watched for a start-of-line ``{``. From that point
    the buffer is accumulated until the JSON object is balanced; then it is
    parsed, validated against the registered tool names, and emitted as a
    proper OpenAI ``tool_calls`` delta.  If the buffer never completes or the
    parsed name is unknown, the withheld text is flushed back as content.
  * Tool results (``role: "tool"``) are folded into the next user turn,
    giving the model exactly the context it needs to continue.
"""

from __future__ import annotations

import json as _json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any

CODING_PREFIX = "cd:"

# Bump when the protocol prompt or parser behaviour changes materially.
# Exposed via /health so a deployment can be verified from outside.
PROMPT_VERSION = 12
# History: v1 = original, v2 = autonomous strengthen, v3 = 5-fix,
#          v4 = inline tool-call detection (no ^ anchor),
#          v5 = visible assistant tool_calls + continuation nudge,
#          v6 = multi-format parser (<tool_call> XML tags + JSON) + example,
#          v7 = <<<GLM_TOOL>>> sentinel protocol + fuzzy payload parsing,
#          v8 = few-shot protocol priming + _no_tool_call stall nudge,
#          v9 = unbounded batch consume + all-cuts closer + smarter JSON
#               repair + flush parse-error recovery + prompt escaping rules.
#          v11 = native-dialect tiers (fenced JSON, XML invoke, verb-attr),
#               bank-driven, no sentinel required;
#          v12 = PROMPT FLIP: teach native chat style (fenced JSON / XML
#               invoke) instead of sentinels — sentinel path = legacy fallback.
#          v10 = anchored raw-region extraction (heredoc-class rescue): string
#               interiors are cut raw between envelope anchors and re-encoded
#               with json.dumps, so raw newlines / unescaped quotes / python-
#               dict quoting inside a command can no longer break the call.

# ---------------------------------------------------------------------------
# prompt compiler
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = """You are an autonomous coding agent. You MUST use tools to accomplish tasks — never end a turn with only text.

## Critical rule
EVERY response must include at least one tool call. You may write a brief sentence
first ("I will read the codebase..."), but the tool call MUST appear in the same
response. A response without a tool call ends your turn and ABANDONS the task.

## Tool calling format — your natural chat style
Call tools the way you naturally write them in chat. The receiver parses your
call from the response text. Both of these shapes work:

A JSON call object in a ```json fence (recommended):

```json
{{"name": "Bash", "arguments": {{"command": "ls -la src/"}}}}
```

An XML invoke block:

<invoke name="Bash">
<parameter name="command">ls -la src/</parameter>
</invoke>

Several parallel calls: put several JSON objects in one fenced array, or
several invoke blocks in one <function_calls> wrapper.

Rules:
- ONE call per JSON object; use the exact tool names from the list below.
- The call block must be clearly delimited (a fence or XML tags), separate
  from surrounding prose.
- Multi-line command strings (heredocs, scripts) are fine as-is inside the
  value — write them exactly as you would in a terminal.
- To call several tools in one turn, emit several blocks.

After the tool result arrives, IMMEDIATELY call the next tool or write your final
answer. Keep working until the task is 100% done. Do NOT stop to ask permission.

## Available tools
{tools_section}"""


def _json_type(prop: dict[str, Any]) -> str:
    """Map a JSON Schema property to a human-readable type hint."""
    t = prop.get("type", "string")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    enum = prop.get("enum")
    if enum:
        return " | ".join(_json.dumps(v) for v in enum)
    if t == "array":
        items = prop.get("items", {})
        return f"array of {_json_type(items)}"
    return t


def tools_to_section(tools: list[dict[str, Any]]) -> str:
    """Render an OpenAI ``tools`` array into the prompt's tool section."""
    lines: list[str] = []
    for t in tools:
        func = t.get("function", t)
        name = func.get("name", "unknown")
        desc = func.get("description", "") or ""
        params = (func.get("parameters") or {}).get("properties") or {}
        required = (func.get("parameters") or {}).get("required") or []
        lines.append(f"- **{name}**: {desc}")
        for pname, pdef in params.items():
            req = " (required)" if pname in required else ""
            pdesc = pdef.get("description", "") or ""
            lines.append(f"  - `{pname}`: {_json_type(pdef)}{req} — {pdesc}")
    return "\n".join(lines)


def build_param_map(tools: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Extract {tool_name: {param_name, ...}} from the tools array.
    Used by ToolParser to normalize camelCase argument keys to snake_case
    when the model emits e.g. filePath instead of file_path."""
    result: dict[str, set[str]] = {}
    for t in tools:
        func = t.get("function", t)
        name = func.get("name", "")
        params = (func.get("parameters") or {}).get("properties") or {}
        if name:
            result[name] = set(params.keys())
    return result


def build_tool_prompt(tools: list[dict[str, Any]]) -> str:
    """Return the system prompt content for a tool-equipped request."""
    return _SYSTEM_PROMPT.format(tools_section=tools_to_section(tools))


def build_coding_prompt(tools: list[dict[str, Any]] | None) -> str | None:
    """Return the coding system prompt, or None when no tools are configured."""
    if not tools:
        return None
    return build_tool_prompt(tools)


# ---------------------------------------------------------------------------
# always-tool fallback mode (toggleable from the dashboard)
# ---------------------------------------------------------------------------
# When ON, any cd: response that ends WITHOUT a tool call gets a synthetic
# nudge call injected, so the agent loop cannot die silently.  Escalation is
# derived from the request's own history (stateless — no server-side conv
# state): the number of trailing assistant turns that already ended in a
# _no_tool_call nudge.
#   0 prior nudges -> hard nudge ("emit the call NOW")
#   1 prior nudge  -> intent nudge (asks the model to either emit the call or
#                     clearly declare completion; a declared finish or any
#                     tool call satisfies it)
#   2+ prior       -> pass through raw (the model has resisted twice; forcing
#                     a third loop would spin forever)

NUDGE_TOOL = "_no_tool_call"


# Harness rejection of a synthetic nudge call. Clients that fail the call
# send back this error text WITHOUT preserving the assistant tool_calls turn,
# so counting only assistant-nudge turns never accumulates — the proxy then
# nudges forever (observed live: infinite nudge loop on a finished task).
# Any trailing message matching this counts as a spent nudge.
_NUDGE_REJECT_RE = re.compile(
    r"tool not found:?[\s`]*_no_tool_call|tool not found:?[\s`]*_tool_parse_error",
    re.I)


def _nudge_level(messages: list[dict[str, Any]]) -> int:
    """Count spent nudges across the trailing exchange, stopping at the first
    REAL action. The live failure shape was: assistant plain-text -> tool
    rejection ('Tool not found: _no_tool_call') -> assistant plain-text ->
    rejection ... — the harness returns rejections without preserving the
    assistant tool_calls turn, so a scan that stops at the first plain-text
    assistant message counts zero and the proxy nudges forever.

    Walk backwards; count every nudge call and every rejection signature;
    look past user/tool result turns; stop at the first REAL assistant
    tool call or the conversation start."""
    n = 0
    for m in reversed(messages):
        role = m.get("role")
        content = m.get("content") or ""
        if not isinstance(content, str):
            try:
                content = " ".join(
                    c.get("text", "") if isinstance(c, dict) else str(c)
                    for c in content)
            except Exception:
                content = str(content)
        if _NUDGE_REJECT_RE.search(content):
            n += 1
            continue
        if role == "assistant":
            calls = m.get("tool_calls") or []
            names = {(tc.get("function") or {}).get("name") for tc in calls}
            if names & {NUDGE_TOOL}:
                n += 1
                continue
            if names:  # a REAL tool call — the model obeyed; escalation resets
                break
            continue  # plain-text assistant turn (e.g. a final answer being
                      # re-delivered) — keep scanning for rejections above it
        # user / tool / system turns: user is the START of the current task;
        # anything above it is prior context, so stop there. Tool turns that
        # are not rejections are real results — also stop.
        if role == "user":
            break
        continue
    return n


_COMPLETION_RE = re.compile(
    r"\b(all done|complete[d]?|finished|final state|summary|recap|shipped|"
    r"deployed|verified|no further|that'?s everything|task is complete)\b", re.I)


def build_nudge_call(level: int, last_text: str) -> dict[str, Any]:
    """The synthetic tool call injected on a tool-less response."""
    # Completion-aware: a level-0 message that already reads like a finished
    # summary gets the soft emit-or-finish hint right away — a real final
    # answer shouldn't burn two nudge round-trips before passing through.
    soft = level > 0 or bool(_COMPLETION_RE.search(last_text or ""))
    if not soft:
        args = {
            "hint": "You ended your turn WITHOUT any tool call — the task is "
                    "stalled. Re-emit the tool call for the action you "
                    "described, as a fenced JSON call or XML invoke block, NOW.",
            "you_said": last_text[-400:],
        }
    else:
        args = {
            "hint": "This is a second reminder. If your task is FINISHED, reply "
                    "with your final answer as plain text and it will be "
                    "delivered untouched — no tool call needed. If it is NOT "
                    "finished, emit the tool call NOW (fenced JSON or XML invoke).",
            "you_said": last_text[-400:],
        }
    return {"name": NUDGE_TOOL,
            "arguments": _json.dumps(args, ensure_ascii=False)}


# ---------------------------------------------------------------------------
# dashboard prompt injections
# ---------------------------------------------------------------------------

def apply_injections(messages: list[dict[str, Any]], model_id: str) -> list[dict[str, Any]]:
    """Splice operator-configured prompts (dashboard → Prompts tab) into the
    message list.  Each injection carries a role (system/user/assistant), a
    position (start / after_system / before_last_user / end), and an optional
    model_filter (substring match on the requested id, '' = every model).

    Applied to EVERY request (cd: and plain) after coding-mode folding, before
    the body is built.  Returns a NEW list; the caller's list is untouched.
    """
    from . import db
    try:
        rows = [r for r in db.list_injections() if r.get("enabled")]
    except Exception:
        return messages
    if not rows:
        return messages
    low_model = model_id.lower()
    matched = [r for r in rows
               if not (r.get("model_filter") or "").strip()
               or (r.get("model_filter") or "").strip().lower() in low_model]
    if not matched:
        return messages

    out = list(messages)

    def _find_last_system() -> int:
        for i in range(len(out) - 1, -1, -1):
            if out[i].get("role") == "system":
                return i
        return -1

    def _find_last_user() -> int:
        for i in range(len(out) - 1, -1, -1):
            if out[i].get("role") == "user":
                return i
        return -1

    # apply end->start so earlier insert positions keep valid indices
    order = {"end": 0, "before_last_user": 1, "after_system": 2, "start": 3}
    for r in sorted(matched, key=lambda x: (order.get(x["position"], 2), x["id"])):
        msg = {"role": r["role"], "content": r["content"]}
        pos = r["position"]
        if pos == "start":
            out.insert(0, msg)
        elif pos == "after_system":
            i = _find_last_system()
            out.insert(i + 1, msg)
        elif pos == "before_last_user":
            i = _find_last_user()
            out.insert(max(i, 0), msg)
        else:  # end
            out.append(msg)
    return out


# ---------------------------------------------------------------------------
# incremental parser
# ---------------------------------------------------------------------------

# A tool-call JSON object opening — matches anywhere in the buffer, not just
# at line start, because the model often emits the JSON inline after text.
_TOOL_START = re.compile(r"\{\s*\"name\"\s*:")

# A bare opening brace — used to enter tool-detection mode BEFORE the
# full regex can match, so we don't leak the `{` as content.
_MAYBE_TOOL = re.compile(r"\{")

# After the brace, if the first non-whitespace token is NOT a string, it
# can't be a {"name": ...} tool call — flush immediately.
_NON_TOOL_LEAD = re.compile(r"^\s*\{\s*[^\"\s]", re.MULTILINE)

# A complete key that is NOT "name" — once we see the full key, we know
# this isn't a tool call and can flush it.
_NON_NAME_KEY = re.compile(r"^\s*\{\s*\"(?!name\")[^\"]+\"\s*:", re.MULTILINE)

# Ensures we only strip exactly one whitespace-trimmed leading JSON object.
_TOOL_EXTRACT = re.compile(r"^\s*(\{.*?\})\s*$", re.DOTALL)

# v11 native-dialect fence detection: a line-start ``` optionally tagged
# (```json). The BANK showed the model's natural calls arrive fenced.
_FENCE_OPEN_RE = re.compile(r"^```[a-zA-Z0-9_-]*[ \t\r]*$", re.MULTILINE)
_FENCE_CLOSE_RE = re.compile(r"^```[ \t\r]*$", re.MULTILINE)
# A fence-shaped fragment at the END of a buffer/flush region — either a
# still-streaming fence line (hold it) or a glitched mid-line "```json" the
# model glued onto prose right before a REAL fence (strip it on entry).
_FENCE_PARTIAL_RE = re.compile(r"(`{1,}[a-zA-Z0-9_-]*[ \t]*\n)?`{1,}[a-zA-Z0-9_-]*[ \t]*\n?$")
_FENCE_STRAY_END_RE = re.compile(r"```[a-zA-Z0-9_-]*[ \t]*\n?$")

# XML-tag tool calls — GLM-5.2 and older drift to this shape despite the JSON
# protocol prompt:
#   <tool_call>Read file_path="src/app.py"</arg_value></tool_call>
# and GLM-4.x special-token sections carry a JSON array of calls:
#   <|tool_calls_section_begin|>[{"name": ..., "arguments": {...}}]<|tool_calls_section_end|>
_XML_OPEN = re.compile(r"<tool_call\b[^>]*>|<\|tool_calls_section_begin\|>")
_XML_CLOSE = re.compile(r"</tool_call\s*>|<\|tool_calls_section_end\|>")
_XML_NAME = re.compile(r"\s*([A-Za-z_][\w.-]*)")

# v11 native XML dialects (bank round-2): <invoke name=X>/<parameter> blocks,
# optionally ml:-namespaced and wrapped in <function_calls>. Detected straight
# in the buffer — the model emits them WITHOUT fences around them.
_INVOKE_OPEN = re.compile(r"<(?:ml:)?(?:function_calls|invoke)\b[^>]*>")
_INVOKE_CLOSE = re.compile(r"</(?:ml:)?(?:function_calls|invoke)>")


def _tag_name(open_tag: str) -> str:
    """Extract the bare tag name from an opening tag (ml:-aware)."""
    m = re.match(r"<((?:ml:)?[\w-]+)", open_tag)
    return m.group(1) if m else ""


def _verb_open_close(tag: str) -> str:
    return f"</{tag}>"


# v11 verb-attr XML: <write_file path="/tmp/x">...body...</write_file> — the
# BANK round-1 Write-2 shape. The tag IS the tool name (full name — the close
# tag uses it verbatim); attributes are string args; a bare body block
# (<content>...</content>) is a raw arg.
_VERB_TAG = re.compile(r"<([a-zA-Z][a-zA-Z0-9_]*)\b([^>]*)>")
_XML_ARG = re.compile(r"([\w-]+)\s*=\s*\"((?:[^\"\\]|\\.)*)\"")

# <arg_key> tag style seen from GLM-5.2 with search on:
#   <tool_call>Read<arg_key>file_path</arg_key> "C:\x\y.py"</tool_call>
_ARGKEY_PAIR = re.compile(r"<arg_key>\s*([\w-]+)\s*</arg_key>\s*\"?((?:[^\"\\]|\\.)*)\"?")
_ARGKEY_NAME = re.compile(r"^\s*(?:<tool_call\b[^>]*>\s*)?([A-Za-z_][\w.-]*)")

# Loose extraction: any "name"-ish key followed by a tool-looking word, plus
# whatever "key": value pairs can be scavenged from the wreckage.
_LOOSE_NAME = re.compile(r"\"?\b(?:name|tool|tool_name)\b\"?\s*[:=]\s*\"?([A-Za-z_][\w.-]*)", re.I)
_LOOSE_PAIR = re.compile(r"\"([\w-]+)\"\s*:\s*(\"(?:[^\"\\]|\\.)*\"|-?\d+(?:\.\d+)?|true|false|null|\[[^\]]*\])")

# An announced-but-never-emitted action near the end of a text-only turn:
# "Now I'll create the task list…" then the model just stops.  We nudge.
_INTENT_RE = re.compile(
    r"\b(i['’]?ll|i will|let me|i['’]?m going to|now i\b|next i\b|first,? i\b)\b", re.I)

# Open markers arrive char-by-char in the stream, so we must also withhold a
# trailing PARTIAL marker ("<to", "<tool_call_se", …) until more text lands.
_XML_OPENS = ("<tool_call", "<|tool_calls_section_begin")

# The v7 sentinel: <<<GLM_TOOL>>> … <<<GLM_TOOL>>> wraps one tool call.  The
# model wraps WHATEVER syntax it drifts to inside the markers; we fuzzy-parse
# the payload.  Much more reliable than demanding exact JSON syntax.
SENTINEL = "<<<GLM_TOOL>>>"
_FENCE3 = chr(96) * 3  # ``` for native-style hint strings
_SENT_RE = re.compile(re.escape(SENTINEL), re.IGNORECASE)

# All streaming markers we withhold partial prefixes of.  Sentinel first so a
# bare "<<<" isn't mistaken for anything else.
_PARTIALS = (SENTINEL,) + _XML_OPENS


def _marker_suffix(tail: str) -> int:
    """Length of the trailing partial-marker suffix (0 = none).
    Case-insensitive: a streamed lowercase marker must be withheld just
    like the canonical one, or its chars flush out as content and the
    completed marker is never recognized."""
    best = 0
    low = tail.lower()
    for m in _PARTIALS:
        ml = m.lower()
        for l in range(min(len(m), len(tail)), best, -1):
            if low.endswith(ml[:l]):
                best = l
                break
    if best:
        return best
    # Full marker word whose '>' (possibly after streamed attributes) hasn't
    # arrived yet — e.g. "<tool_call type=\"fun\".
    for m in _XML_OPENS:
        i = tail.rfind(m)
        if i != -1 and ">" not in tail[i + len(m):]:
            return len(tail) - i
    # A trailing fence-shaped run (```/``/` plus optional tag chars) may be a
    # fence line still streaming. _FENCE_OPEN_RE is line-start anchored, so
    # once a leading backtick flushes as content the completed line can never
    # match — hold the run; the next chunk resolves it into a real fence or
    # prose, and the end-of-stream flush releases it.
    mp = _FENCE_PARTIAL_RE.search(tail)
    if mp:
        return len(mp.group(0))
    return 0


def _repair_json(s: str) -> str | None:
    """Best-effort repair of malformed JSON emitted by the model.

    Handles the two failures seen live: unescaped quotes inside string values
    (a closing quote is one followed — after optional spaces — by , } ] : or
    end-of-input; any other quote gets escaped) and invalid backslash escapes
    (lone \\U in Windows paths becomes \\\\U).
    """
    out: list[str] = []
    i, n = 0, len(s)
    in_str = False
    while i < n:
        ch = s[i]
        if not in_str:
            if ch == '"':
                in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "\\":
            nxt = s[i + 1] if i + 1 < n else ""
            if nxt in '"\\/bfnrt' or nxt == "u":
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            out.append("\\\\")  # invalid escape (e.g. \U) — double it
            i += 1
            continue
        # Escape unescaped real newlines inside string values — the model
        # emits multi-line commands (cd ... &&\npython ...) as literal newlines
        # inside the JSON string, which is invalid JSON.  Without this fix
        # json.loads fails and the payload falls through to the less-reliable
        # loose regex.  Escaping them as \n makes strict JSON parsing succeed.
        if ch == "\n":
            out.append("\\n")
            i += 1
            continue
        if ch == "\r":
            out.append("\\r")
            i += 1
            continue
        if ch == "\t":
            out.append("\\t")
            i += 1
            continue
        if ch == '"':
            j = i + 1
            while j < n and s[j] in " \t\r\n":
                j += 1
            if j >= n or s[j] in ",}]:":
                # Followed by a structural char — USUALLY the real close, but
                # a comma can also sit inside the string value itself
                # (echo "hello", world / grep -E "foo", file). A real JSON
                # comma is followed by the next key or value; an in-string
                # one is followed by ordinary prose. Peek: if the token after
                # the comma can't start a JSON value, keep the quote escaped.
                if j < n and s[j] == ',' and j + 1 < n:
                    k = j + 1
                    while k < n and s[k] in " \t\r\n":
                        k += 1
                    if k < n and s[k] not in '"{[-0123456789tfn':
                        out.append('\\"')  # embedded quote — escape it
                        i += 1
                        continue
                out.append('"')  # real string close
                in_str = False
            else:
                out.append('\\"')  # embedded quote — escape it
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# --------------------------------------------------------------------------- #
# v10: anchored raw-region extraction (heredoc-class rescue)
# --------------------------------------------------------------------------- #
# Why: strict JSON and _repair_json INTERPRET the payload, so a command string
# that carries raw newlines + unescaped quotes + backslashes (a heredoc, a
# Windows path, embedded code) breaks in dozens of places at once and the
# repair ladder drowns. But the sentinel envelope anchors both ENDS of the
# call, and the envelope shape ({"name": .., "arguments": {..}}) anchors
# every structural position. So this tier never interprets string interiors
# at all: it cuts each value RAW between its anchors and json.dumps() it —
# the interior is valid JSON by construction, whatever it contains.

_ANCH_NAME_DQ = re.compile(r'"(?:name|tool|tool_name)"\s*:\s*"([^"\\\n\r]*)"')
# ANY variant matches the same three key spellings with either quote style
_ANCH_NAME_ANY = re.compile(r'[\'\"]?(?:name|tool|tool_name)[\'\"]?\s*:\s*[\'\"]([A-Za-z_][\w.-]*)[\'\"]')
# key may be quoted with EITHER quote style (JSON "arguments" or python
# 'arguments'); bare python style too, and the opening brace may itself be
# single-quoted (python dict written as 'arguments': '{'file': 'v'}).
# Bank round-1 also saw "input" as the args envelope key.
_ANCH_ARGS = re.compile(r'[\'\"]?(?:arguments|parameters|args|input)[\'\"]?\s*:\s*[\'\"]?\{')
_ANCH_KEY_DQ = re.compile(r'"[^"\n\r]*"\s*:')
_ANCH_KEY_BARE = re.compile(r'[^\s:,{}"\'\]]+\s*:')
_WS = " \t\r\n"


def _anch_next_is_key(region: str, pos: int) -> bool:
    """After a quote+comma: does a key token follow? (strong value boundary)"""
    k = pos
    n = len(region)
    while k < n and region[k] in _WS:
        k += 1
    if k >= n:
        return True          # trailing comma — tolerate as region end
    if region[k] == '"':
        return bool(_ANCH_KEY_DQ.match(region, k))
    if region[k].isalnum() or region[k] == "_":
        return bool(_ANCH_KEY_BARE.match(region, k))
    return False


def _anch_close_of_value(region: str, v0: int,
                          q: str = '"') -> int | None:
    """Scan from v0 for the value string's STRONG closing quote.

    A quote (matching the opener ``q``) is a close only when followed (after
    whitespace) by the region end, a structural close, or a comma that
    introduces the next key token.  Escaped quotes (odd backslash run
    before) are never closes.
    """
    j = v0
    n = len(region)
    while j < n:
        if region[j] != q:
            j += 1
            continue
        # escaped? count preceding backslashes
        b = j - 1
        run = 0
        while b >= 0 and region[b] == "\\":
            run += 1
            b -= 1
        if run % 2 == 1:
            j += 1
            continue
        r = j + 1
        while r < n and region[r] in _WS:
            r += 1
        if r >= n or region[r] in "}]":
            return j
        if region[r] == "," and _anch_next_is_key(region, r + 1):
            return j
        j += 1
    return None


def _anch_decode_raw(raw: str) -> Any:
    """Turn a captured RAW string interior into its intended value.

    If the raw content is itself well-formed JSON string syntax (proper
    \\" / \\\\ / \\n escapes), strict-decode it. Otherwise it carries REAL
    characters (heredoc newlines, raw quotes) — pass through as-is;
    json.dumps at the end re-encodes them safely.
    """
    try:
        return _json.loads('"' + raw + '"')
    except Exception:
        return raw


def _anch_backward_close(region: str) -> int | None:
    """Position of the region's LAST value's closing quote (end-anchored).

    A closed region (fenced block / brace-bounded object) pins its own end:
    the last string value's close is the final quote in the region. Interior
    noise — script text with quote+brace adjacency — cannot fake this anchor
    because it sits OUTSIDE the noise, at the structural end."""
    k = len(region) - 1
    while k >= 0 and region[k] in _WS:
        k -= 1
    if k >= 0 and region[k] in "\"'":
        return k
    return None


# Next-key boundary: a value close is the quote immediately preceding the NEXT known argument key (quote+comma+key+colon). Script noise cannot fake the full structural signature.
_ANCH_KNOWN_KEYS = (
    "file_path",
    "content",
    "command",
    "path",
    "pattern",
    "url",
    "prompt",
    "old_string",
    "new_string",
    "old_str",
    "new_str",
    "body",
    "text",
    "cmd",
    "limit",
    "offset",
    "timeout",
    "edits",
    "todos",
    "glob",
    "query",
    "arguments",
    "parameters",
)


def _anch_next_key_close(region: str, v0: int) -> int | None:
    best = None
    for key in _ANCH_KNOWN_KEYS:
        pat = re.compile(chr(34) + chr(92) + 's*,' + chr(92) + 's*' + chr(34) + re.escape(key) + chr(34) + chr(92) + 's*:')
        m = pat.search(region, v0)
        if m:
            q = m.start()
            while q >= v0 and region[q] not in chr(34) + chr(39):
                q -= 1
            if q >= v0 and region[q] in chr(34) + chr(39):
                if best is None or q < best:
                    best = q
    return best


def _split_top_objects(s: str) -> list[str]:
    """Split a block into top-level brace-balanced JSON objects.
    String-aware (quotes tracked, escapes honored) so boundaries inside
    string values never split. [] when the first object never closes."""
    objs: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] != chr(123):
            i += 1
            continue
        depth = 0
        instr = False
        esc = False
        j = i
        while j < n:
            ch = s[j]
            if esc:
                esc = False
            elif ch == chr(92):
                esc = True
            elif ch == chr(34):
                instr = not instr
            elif not instr:
                if ch == chr(123):
                    depth += 1
                elif ch == chr(125):
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if j >= n:
            break  # unterminated first object
        objs.append(s[i:j + 1])
        i = j + 1
    return objs


def _anch_known_key_split(region: str, keys: frozenset) -> dict[str, str] | None:
    import re as _re
    DQ = chr(34)
    SQ = chr(39)
    BS = chr(92)
    positions = []
    for key in keys:
        pat = _re.compile(DQ + key + DQ + BS + "s*:")
        for m in pat.finditer(region):
            positions.append((m.start(), m.end(), key))
    if not positions:
        return None
    positions.sort()
    args: dict[str, str] = {}
    for idx, (kpos, vend, key) in enumerate(positions):
        if idx + 1 < len(positions):
            nxt = positions[idx + 1][0]
            val = region[vend:nxt]
        else:
            val = region[vend:]
        val = val.lstrip().lstrip(",").lstrip()
        if val.startswith(DQ) or val.startswith(SQ):
            val = val[1:]
        if val.endswith(DQ) or val.endswith(SQ):
            val = val[:-1]
        if key not in args:
            args[key] = val
    return args if args else None


def _anch_walk_region(region: str, require_closed: bool,
                      close_braces: str) -> dict[str, Any] | None:
    """Key/value walk for an anchored region (never interprets interiors).

    End-anchored retry: the forward close-of-value heuristic can be fooled
    by quote+brace adjacency inside a RAW script value (a quote followed by
    a closing brace looks like a structural close, truncating the value
    mid-script and killing the walk). When that happens, the walk retries
    with the most-recent suspect value's close pinned to the region's
    final quote — the backward anchor the noise cannot fake. The retry
    only fires on walks that already died: zero risk to passing paths.
    """
    bclose = _anch_backward_close(region)

    def _walk(pin: int) -> tuple[dict[str, Any] | None, int]:
        args: dict[str, Any] = {}
        suspect = -1
        i = 0
        n = len(region)
        while i < n:
            while i < n and region[i] in _WS:
                i += 1
            if i >= n:
                break
            ch = region[i]
            if ch == "," or ch in close_braces:
                i += 1
                continue
            if ch in "\"'":                   # quoted key (JSON or python style)
                j = i + 1
                while j < n and region[j] != ch:
                    j += 1
                if j >= n:
                    return (None, suspect)
                key = region[i + 1:j]
                i = j + 1
            elif ch.isalnum() or ch == "_":  # bare (Python-dict style) key
                j = i
                while j < n and region[j] not in ":" + _WS:
                    j += 1
                key = region[i:j]
                i = j
            else:
                return (None, suspect)       # not a key:value shape at all
            while i < n and region[i] in _WS:
                i += 1
            if i >= n or region[i] != ":":
                return (None, suspect)
            i += 1
            while i < n and region[i] in _WS:
                i += 1
            if i >= n:
                break
            if region[i] in "\"'":           # string value — RAW capture
                v0 = i + 1
                close = _anch_close_of_value(region, v0, region[i])
                if close is None:
                    nk = _anch_next_key_close(region, v0)
                    if nk is not None and nk >= v0:
                        close = nk    # next known key: value true close
                    elif bclose is not None and v0 <= bclose:
                        close = bclose   # end-anchored: runs to the region end
                    elif require_closed:
                        return (None, suspect)
                    else:
                        close = n        # terminated call, unterminated value
                elif pin == v0:
                    # retry: the pinned suspect value — prefer the NEXT-KEY
                    # boundary (recovers following keys like file_path) over
                    # the region-end pin (which swallows them)
                    nk2 = _anch_next_key_close(region, v0)
                    if nk2 is not None and nk2 >= v0:
                        close = nk2
                    elif bclose is not None and bclose >= v0:
                        close = bclose
                elif pin < 0 and bclose is not None and v0 < bclose \
                        and close < bclose:
                    suspect = v0         # forward close precedes the pin —
                                       # this may be the truncated last value
                args[key] = _anch_decode_raw(region[v0:close])
                i = close + 1
            elif region[i] in "[{":          # structured value — strict parse
                open_ch = region[i]
                close_ch = "}" if open_ch == "{" else "]"
                depth = 0
                instr = False
                esc2 = False
                j = i
                while j < n:
                    c2 = region[j]
                    if esc2:
                        esc2 = False
                    elif c2 == "\\":
                        esc2 = True
                    elif c2 == "\"":
                        instr = not instr
                    elif not instr:
                        if c2 == open_ch:
                            depth += 1
                        elif c2 == close_ch:
                            depth -= 1
                            if depth == 0:
                                break
                    j += 1
                frag = region[i:j + 1] if j < n else region[i:]
                try:
                    args[key] = _json.loads(frag)
                except Exception:
                    return (None, suspect)
                i = j + 1
            else:                              # bare token: number/bool/word
                j = i
                while j < n and region[j] not in "," + _WS + "}":
                    j += 1
                tok = region[i:j]
                if len(tok) >= 2 and tok[0] == tok[-1] == "'":
                    tok = tok[1:-1]
                if tok in ("true", "false", "null"):
                    args[key] = {"true": True, "false": False,
                                 "null": None}[tok]
                else:
                    try:
                        args[key] = _json.loads(tok)
                    except Exception:
                        args[key] = tok
                i = j
        if not args:
            return (None, suspect)
        return (args, suspect)

    args, suspect = _walk(-1)
    if args is None and suspect >= 0:
        args, _ = _walk(suspect)
    return args


def _anchored_flat(body: str, nm: re.Match,
                   require_closed: bool) -> tuple[str, dict[str, Any]] | None:
    """FLAT envelope: {"tool": "bash", "command": "..."} — args at top
    level, no arguments/input key. Walks the flat region with the same
    never-interpret-interiors scanner, from just after the name pair to the
    end-anchored close brace."""
    # region = everything after the name pair's comma up to the final }
    k = len(body) - 1
    while k >= 0 and body[k] in _WS:
        k -= 1
    if k < 0 or body[k] != "}":
        if require_closed:
            return None
        k = len(body)
    start = nm.end()
    # skip the comma after the name pair
    while start < k and body[start] in _WS:
        start += 1
    if start < k and body[start] == ",":
        start += 1
    region = body[start:k]
    args = _anch_walk_region(region, require_closed, "}")
    if args is None:
        args = _anch_known_key_split(region, frozenset(_ANCH_KNOWN_KEYS))
        if args is None:
            return None
    # the flat region of a MIXED emission still contains the (empty)
    # envelope key — drop it so it never surfaces as a spurious arg
    for env_key in ("arguments", "parameters", "args", "input"):
        args.pop(env_key, None)
    if not args:
        return None
    return (nm.group(1), args)


def _anchored_extract(body: str, *, require_closed: bool
                      ) -> tuple[str, dict[str, Any]] | None:
    """Raw-region parse of one sentinel payload. Returns (name, args) or
    None when the shape doesn't fit (caller falls to the next tier).

    require_closed=True (flush path): only accept a fully brace-matched
    arguments region — a truncated stream must surface as _tool_parse_error,
    never as a half command. require_closed=False: a TERMINATED sentinel
    proves the emission is complete, so a missing close falls back to the
    payload end (interiors may hold unbalanced braces — e.g. Python code).
    """
    nm = _ANCH_NAME_DQ.search(body) or _ANCH_NAME_ANY.search(body)
    if not nm:
        return None
    name = nm.group(1)
    am = _ANCH_ARGS.search(body, nm.end())
    if am is None:
        # FLAT envelope (bank round-1): {"tool": "bash", "command": "..."}
        # — args sit at top level with no arguments/input key. The name pair
        # itself ends at a comma; the flat region runs to the object close,
        # which the backward }} pin finds at the payload end.
        after = body[nm.end():]
        mcomma = re.match(r"\s*,", after)
        if mcomma is None:
            return None
        flat = _anchored_flat(body, nm, require_closed)
        return flat
    # ---- region end: forward brace-match, then backward }} pin -----------
    i = am.end()          # just past the opening {
    depth = 1
    in_str = False
    esc = False
    fwd = None
    while i < len(body):
        ch = body[i]
        if esc:
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == '"':
            in_str = not in_str
        elif not in_str:
            if ch == "{}"[0]:
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    fwd = i
                    break
        i += 1
    # backward pin: a terminated call ends with }} (args close + object
    # close) possibly with whitespace — anchored at the payload's true end,
    # immune to interior quote desync
    bwd = None
    k = len(body) - 1
    while k >= 0 and body[k] in _WS:
        k -= 1
    if k >= 0 and body[k] == "}":
        k -= 1
        while k >= 0 and body[k] in _WS:
            k -= 1
        if k >= 0 and body[k] == "}":
            bwd = k
    if fwd is not None and bwd is not None:
        end = fwd if fwd == bwd else bwd   # end-anchored wins on disagreement
    elif fwd is not None:
        end = fwd
    elif bwd is not None:
        end = bwd
    else:
        if require_closed:
            return None
        end = len(body)
    region = body[am.end():end]
    args = _anch_walk_region(region, require_closed, "}]")
    if args is None:
        # EMPTY envelope ({} region): a mixed emission carries the real
        # args at top level (command outside the arguments object).
        if region.strip() in ("", "{}"):
            return _anchored_flat(body, nm, require_closed)
        return None
    return (name, args)


class ToolParser:
    """Stateful incremental parser that watches an answer buffer for tool calls.

    One parser per stream.  Feed ``feed(delta_text)`` and collect either
    content deltas or tool-call events via ``consume()``.

    ``consume`` yields ``{"type": "content", "delta": str}`` or
    ``{"type": "tool_call", "name": str, "arguments": str}``.  The caller
    maps these into OpenAI streaming chunks.
    """

    def __init__(self, registered_names: set[str] | None = None,
                 param_map: dict[str, set[str]] | None = None):
        self._names = registered_names or set()
        self._params = param_map or {}
        self._buf = ""          # full answer text so far (de-chunked)
        self._sent = 0          # bytes already yielded as content
        self._mode: str | None = None  # None=scanning | "json" | "xml" | "sent" | "fence" | "invoke" | "verb"
        self._fence_open_len = 0       # chars consumed by the opening fence line
        self._fence_tag = ""           # language tag of the open fence (json/bash/...)
        self._native_tag = ""          # opening tag name for invoke/verb modes
        # >= 1 call emitted: later plain TEXT is suppressed (noise), but more
        # tool-call candidates (sentinels, JSON, XML) are still parsed so a
        # turn can carry several parallel calls.
        self._tool_emitted = False
        self._saw_sentinel = False  # sentinel seen -> protocol taught -> bash fences are examples

    def feed(self, delta: str) -> None:
        self._buf += delta

    def _text(self, events: list[dict[str, Any]], text: str) -> None:
        """Queue a content delta — dropped entirely after a tool call."""
        if text and not self._tool_emitted:
            events.append({"type": "content", "delta": text})

    def consume(self) -> list[dict[str, Any]]:
        """Yield pending events.  Call after each ``feed``."""
        events: list[dict[str, Any]] = []

        # Redispatch: a completed candidate (or a flushed prose brace) may
        # leave more candidates later in the same buffer — a single chunk can
        # carry a whole batch of parallel calls. Every iteration either
        # advances _sent or switches mode (withholding paths return instead),
        # so the loop always terminates; the bound is a pathological-input
        # safety valve only.
        for _ in range(1000):
            tail = self._buf[self._sent:]
            if not tail:
                return events

            if self._mode is None:
                ms = _SENT_RE.search(tail)
                mx = _XML_OPEN.search(tail)
                mj = _MAYBE_TOOL.search(tail)
                # v11 native-dialect: a ``` fence may wrap a native-style call
                # (bank: 58% of natural emissions are fenced JSON), and bare
                # XML invoke/verb blocks arrive UNFENCED (bank round-2).
                # The fence regexes are LINE-anchored, so the open must scan
                # the FULL buffer: searching only the unsent tail would let
                # its string start act as a phantom line start — a stray
                # mid-line "```json" looks like a real fence line once the
                # prose ahead of it flushed. An unterminated trailing match
                # ($ also matches at buffer end) is skipped so a
                # still-streaming fence line stays held instead of opening a
                # fence with half a tag; the partial withhold keeps it.
                mf = None
                for m in _FENCE_OPEN_RE.finditer(self._buf):
                    if m.start() >= self._sent and m.end() < len(self._buf):
                        mf = m
                        break
                mi = _INVOKE_OPEN.search(tail)
                mv = self._verb_open(tail)
                cands: list[tuple[int, int, str]] = []
                if ms is not None:
                    cands.append((ms.start(), 0, "sent"))
                if mx is not None:
                    cands.append((mx.start(), 1, "xml"))
                if mi is not None:
                    cands.append((mi.start(), 1, "invoke"))
                if mv is not None:
                    cands.append((mv[0], 1, "verb"))
                if mj is not None:
                    cands.append((mj.start(), 2, "json"))
                if mf is not None and (not cands or (mf.start() - self._sent) < min(cands)[0]):
                    # a fence STARTS the earliest candidate — hold text up to
                    # the fence and enter fence mode (withholds the block until
                    # the closing fence arrives, then parses it as a call)
                    pos = mf.start() - self._sent
                    head = tail[:pos]
                    ms_ = _FENCE_STRAY_END_RE.search(head)
                    if ms_:
                        # glitched double-fence: the model glued a stray
                        # mid-line "```json" onto the prose right before the
                        # REAL fence line — strip it so it can't leak as
                        # content around the parsed calls.
                        head = head[:ms_.start()]
                    self._text(events, head)
                    self._sent += pos
                    self._mode = "fence"
                    self._fence_open_len = mf.end() - mf.start()
                    self._fence_tag = (mf.group(0)[3:] or "").strip()
                    continue
                if not cands:
                    # No complete candidate — flush up to a trailing PARTIAL
                    # marker ("<to", "<<<GLM_TO"), which is withheld until the
                    # next chunk completes (or disproves) it.
                    part = _marker_suffix(tail)
                    safe = tail[: len(tail) - part] if part else tail
                    self._text(events, safe)
                    self._sent += len(safe)
                    return events
                pos, _, kind = min(cands, key=lambda c: (c[0], c[1]))
                self._text(events, tail[:pos])
                self._sent += pos
                if kind == "sent":
                    self._saw_sentinel = True
                    self._sent += len(SENTINEL)  # skip the opening marker
                    self._mode = "sent"
                    continue
                if kind == "xml":
                    self._mode = "xml"
                    continue
                if kind == "invoke":
                    # remember WHICH tag opened (function_calls wraps several
                    # invokes; invoke is a single call) so the closer matches
                    self._native_tag = _tag_name(mi.group(0))
                    self._mode = "invoke"
                    continue
                if kind == "verb":
                    self._native_tag = mv[1]
                    self._mode = "verb"
                    continue
                # json candidate — tail[pos] == '{'
                if _NON_TOOL_LEAD.match(tail[pos:]):
                    # '{' followed by a non-string token — a prose brace.
                    # Flush it up to the NEXT candidate (full or partial) so a
                    # real call later in the same chunk still gets detected.
                    rest = tail[pos + 1:]
                    nxts = [p.start() for p in
                            (_MAYBE_TOOL.search(rest), _XML_OPEN.search(rest),
                             _SENT_RE.search(rest)) if p]
                    if nxts:
                        ln = 1 + min(nxts)
                    else:
                        ln = 1 + len(rest) - _marker_suffix(rest)
                    self._text(events, tail[pos: pos + ln])
                    self._sent += ln
                    continue
                self._mode = "json"
                continue

            if self._mode == "fence":
                # v11 native-dialect: hold the fenced block until its closing
                # fence line, then try to resolve the block as call(s). A
                # NON-call fence (ordinary code block) flushes as content —
                # except a bash/sh fence, which the BANK showed doubles as a
                # natural Bash call (heredoc writes in prose).
                me = _FENCE_CLOSE_RE.search(tail, self._fence_open_len)
                if me is None:
                    return events  # withhold until the closing fence arrives
                block = tail[self._fence_open_len: me.start()]
                consumed = me.end()
                calls = self._resolve_native_block(block)
                if not calls and self._fence_tag in ("bash", "sh", "shell", "console") \
                        and block.strip() and not self._saw_sentinel:
                    # the model's natural "run this" dialect: a bash fence in
                    # an agent response is a command it wants executed
                    c = self._validated("Bash", {"command": block.strip("\n")})
                    if c:
                        from .debug import dbg
                        dbg("parser", tier="bash-fence", chars=len(block))
                        calls = [c]
                self._sent += consumed
                self._mode = None
                self._fence_open_len = 0
                self._fence_tag = ""
                if calls:
                    for c in calls:
                        events.append({"type": "tool_call", "name": c["name"],
                                       "arguments": _json.dumps(c["arguments"], ensure_ascii=False)})
                    self._tool_emitted = True
                else:
                    # ordinary fenced code — emit WITH its fences (the client
                    # sees the same markdown the model wrote)
                    fenced = "```" + block + "```\n"
                    self._text(events, fenced)
                continue

            if self._mode == "invoke":
                # native XML invoke dialect: hold until the matching close of
                # the tag that opened (function_calls wraps several invokes)
                close_re = re.compile(r"</" + re.escape(self._native_tag) + r"\s*>")
                me = close_re.search(tail)
                if me is None:
                    return events  # withhold until the close tag arrives
                candidate = tail[: me.end()]
                calls = self._resolve_invoke_xml(candidate)
                self._sent += len(candidate)
                self._mode = None
                self._native_tag = ""
                if calls:
                    for c in calls:
                        events.append({"type": "tool_call", "name": c["name"],
                                       "arguments": _json.dumps(c["arguments"], ensure_ascii=False)})
                    self._tool_emitted = True
                else:
                    self._text(events, candidate)
                continue

            if self._mode == "verb":
                close_re = re.compile(r"</" + re.escape(self._native_tag) + r"\s*>")
                me = close_re.search(tail)
                if me is None:
                    return events  # withhold until the close tag arrives
                candidate = tail[: me.end()]
                calls = self._resolve_verb_xml(candidate)
                self._sent += len(candidate)
                self._mode = None
                self._native_tag = ""
                if calls:
                    for c in calls:
                        events.append({"type": "tool_call", "name": c["name"],
                                       "arguments": _json.dumps(c["arguments"], ensure_ascii=False)})
                    self._tool_emitted = True
                else:
                    self._text(events, candidate)
                continue

            if self._mode == "sent":
                m = _SENT_RE.search(tail)
                if m is None:
                    return events  # withhold payload until the closing marker
                # The payload may itself CONTAIN sentinels — the model
                # writing parser test code emits {"content": "assert …"} with
                # literal markers inside JSON string values. The FIRST
                # marker after the opener is then an inner one, and cutting
                # there truncates the JSON mid-string. Collect EVERY marker
                # position in the buffer (the true closer is the last one),
                # then prefer the first cut whose segment is COMPLETE valid
                # JSON (strict): a truncated JSON never strict-parses, so the
                # winning cut is the real closer. The fuzzy ladder runs
                # across cuts ONLY when a cut strictly parses as JSON (the
                # payload is drifted-but-complete); a cut that doesn't even
                # parse as JSON was a truncation point, never a closer.
                cuts = list(_SENT_RE.finditer(tail))
                if not cuts:
                    return events  # no closing marker in this chunk yet
                calls = None
                payload = tail[: cuts[0].start()]
                end = cuts[0].end()
                for mm in cuts:  # strict-first: complete JSON wins
                    cand = tail[: mm.start()]
                    parsed = self._strict_sentinel(cand)
                    if parsed:
                        payload, end, calls = cand, mm.end(), parsed
                        break
                if calls is None:  # fuzzy ladder
                    if len(cuts) == 1:
                        # Only ONE marker — it's the closer, no ambiguity. Run
                        # the full fuzzy ladder (XML/argkey payloads live here
                        # too; they'd never pass a JSON gate).
                        c2 = self._resolve_sentinel(tail[: cuts[0].start()])
                        if c2:
                            payload, end, calls = tail[: cuts[0].start()], cuts[0].end(), c2
                    else:
                        # INNER markers present: a cut whose prefix doesn't
                        # even parse as JSON was a truncation point, not the
                        # closer. Try every JSON-parseable cut, nearest first.
                        for mm in cuts:
                            cand = tail[: mm.start()]
                            if not self._parses_as_json(cand):
                                continue
                            c2 = self._resolve_sentinel(cand)
                            if c2:
                                payload, end, calls = cand, mm.end(), c2
                                break
                        if calls is None:
                            # Nothing JSON-parseable — the LAST marker is the
                            # likeliest closer (inner ones sit inside strings).
                            mm = cuts[-1]
                            cand = tail[: mm.start()]
                            c2 = self._resolve_sentinel(cand)
                            if c2:
                                payload, end, calls = cand, mm.end(), c2
                self._sent += end
                self._mode = None
                if calls:
                    for c in calls:
                        events.append({"type": "tool_call", "name": c["name"],
                                       "arguments": _json.dumps(c["arguments"], ensure_ascii=False)})
                    self._tool_emitted = True
                else:
                    # Total parse failure.  The model CLEARLY tried to call a
                    # tool (it used the sentinels) — emit a synthetic error
                    # call so the harness feeds the failure back and the model
                    # retries, keeping the agent loop alive instead of
                    # dead-ending as plain text.
                    events.append({
                        "type": "tool_call", "name": "_tool_parse_error",
                        "arguments": _json.dumps(
                            {"raw": payload.strip()[:2000],
                             "hint": "unparseable tool call — re-emit as valid JSON "
                                     "inside a ```json fence or an XML invoke block"},
                            ensure_ascii=False)})
                    self._tool_emitted = True
                continue

            if self._mode == "xml":
                me = _XML_CLOSE.search(tail)
                if me is None:
                    return events  # withhold until the closing tag arrives
                candidate = tail[: me.end()]
                calls = self._resolve_xml(candidate)
                if not calls:
                    # v11 fall-through: the BANK shows the model wraps native
                    # dialects (verb-attr XML, invoke blocks, even JSON) inside
                    # a  wrapper — the legacy XML parser can't read
                    # those, but the native resolvers can.
                    calls = self._resolve_native_block(candidate)
                self._sent += len(candidate)
                self._mode = None
                if calls:
                    for c in calls:
                        events.append({"type": "tool_call", "name": c["name"],
                                       "arguments": _json.dumps(c["arguments"], ensure_ascii=False)})
                    self._tool_emitted = True
                else:
                    self._text(events, candidate)
                continue

            # --- json mode -------------------------------------------------
            # First, confirm the candidate actually matches the tool-call
            # signature.  If it doesn't (and we have enough data to know),
            # flush it as content.
            if not _TOOL_START.match(tail):
                if _NON_TOOL_LEAD.match(tail) or _NON_NAME_KEY.match(tail):
                    # Prose brace — but a real sentinel/XML might appear LATER
                    # in the same buffer. Don't flush past it.
                    ms2 = _SENT_RE.search(tail)
                    mx2 = _XML_OPEN.search(tail)
                    mnxt2 = ms2 or mx2
                    if mnxt2 is not None:
                        pre = tail[: mnxt2.start()]
                        self._text(events, pre)
                        self._sent += len(pre)
                        if mnxt2 is ms2:
                            self._sent += len(SENTINEL)
                            self._mode = "sent"
                        else:
                            self._mode = "xml"
                        continue
                    self._mode = None
                    self._text(events, tail)
                    self._sent = len(self._buf)
                    continue
                # Still ambiguous — but if a marker appeared later in the
                # withheld text, the brace was prose: resume at the marker.
                ms = _SENT_RE.search(tail)
                mx = _XML_OPEN.search(tail)
                mnxt = ms or mx
                if mnxt is not None:
                    pre = tail[: mnxt.start()]
                    self._text(events, pre)
                    self._sent += len(pre)
                    if mnxt is ms:
                        self._sent += len(SENTINEL)
                        self._mode = "sent"
                    else:
                        self._mode = "xml"
                    continue
                return events

            # Count braces to find the end of the JSON object.
            depth = 0
            in_string = False
            escape = False
            for idx, ch in enumerate(tail):
                if escape:
                    escape = False
                    continue
                if ch == '\\':
                    escape = True
                    continue
                if ch == '"':
                    in_string = not in_string
                    continue
                if in_string:
                    continue
                if ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        # Complete JSON object found.
                        candidate = tail[: idx + 1]
                        parsed = self._resolve_tool(candidate)
                        self._sent += len(candidate)
                        self._mode = None
                        if parsed:
                            events.append({"type": "tool_call", "name": parsed["name"],
                                           "arguments": _json.dumps(parsed["arguments"], ensure_ascii=False)})
                            self._tool_emitted = True
                        else:
                            # Parse failed — flush as content.
                            self._text(events, candidate)
                        continue  # more calls may follow in this same buffer

            # Still incomplete — stay in json mode, return nothing.
            return events
        return events

    def flush(self) -> list[dict[str, Any]]:
        """Called at stream end.  Any buffered tool-candidate that didn't
        complete is released as content.  A text-only turn that ENDS by
        announcing an action ("Now I'll create the task list…") gets a
        synthetic nudge call so the harness feeds it back and the loop
        survives the model's premature stop."""
        events: list[dict[str, Any]] = []
        if self._mode == "sent":
            # Stream ended mid-sentinel (closing marker missing/truncated).
            # Recover ONLY from complete JSON (strict or repaired) — the deep
            # fuzzy ladders would happily scavenge a half-written command out
            # of a genuinely truncated payload and execute garbage. A total
            # parse failure still means the model TRIED to call a tool, so
            # emit the synthetic _tool_parse_error call (same as consume)
            # instead of dumping the fragment as content — a content flush
            # ends the turn as text-only and kills the agent loop.
            payload = self._buf[self._sent :]
            calls = self._resolve_complete_json(payload)
            if calls:
                for c in calls:
                    events.append({"type": "tool_call", "name": c["name"],
                                   "arguments": _json.dumps(c["arguments"], ensure_ascii=False)})
                self._tool_emitted = True
            elif not self._tool_emitted:
                events.append({
                    "type": "tool_call", "name": "_tool_parse_error",
                    "arguments": _json.dumps(
                        {"raw": payload.strip()[:2000],
                         "hint": "incomplete/unparseable tool call at stream end — "
                                 "re-emit the full call in a " + _FENCE3 + "json fence or an XML invoke block"},
                        ensure_ascii=False)})
                self._tool_emitted = True
            # else: a call already parsed this turn — a trailing incomplete
            # fragment is dropped rather than poisoning the batch.
            self._sent = len(self._buf)
        elif self._mode in ("fence", "invoke", "verb") and not self._tool_emitted:
            # v11: a withheld native block at stream end — the close fence/tag
            # never arrived, but the CONTENT is there. Try a final resolve on
            # the raw fragment (require_closed=False accepts an unterminated
            # value); only dump as content when nothing parses.
            frag = self._buf[self._sent:]
            calls: list[dict[str, Any]] = []
            if self._mode == "fence":
                block = frag[self._fence_open_len:] if len(frag) >= self._fence_open_len else frag
                calls = self._resolve_native_block(block)
                if not calls and self._fence_tag in ("bash", "sh", "shell", "console") \
                        and block.strip() and not self._saw_sentinel:
                    c = self._validated("Bash", {"command": block.strip("\n")})
                    if c:
                        calls = [c]
            elif self._mode == "invoke":
                calls = self._resolve_invoke_xml(frag)
            elif self._mode == "verb":
                calls = self._resolve_verb_xml(frag)
            if calls:
                for c in calls:
                    events.append({"type": "tool_call", "name": c["name"],
                                   "arguments": _json.dumps(c["arguments"], ensure_ascii=False)})
                self._tool_emitted = True
            else:
                events.append({"type": "content", "delta": frag})
            self._sent = len(self._buf)
        elif self._mode is not None and not self._tool_emitted:
            events.append({"type": "content", "delta": self._buf[self._sent :]})
            self._sent = len(self._buf)
        elif not self._tool_emitted:
            remaining = self._buf[self._sent :]
            if remaining:
                events.append({"type": "content", "delta": remaining})
                self._sent = len(self._buf)
        if (not self._tool_emitted and self._names
                and _INTENT_RE.search(self._buf[-250:])):
            events.append({
                "type": "tool_call", "name": "_no_tool_call",
                "arguments": _json.dumps(
                    {"hint": "You announced an action but emitted NO tool call — "
                             "the turn ended and the task stalled. Emit the "
                             ""
                             "right now.",
                     "you_said": self._buf[-300:].strip()},
                    ensure_ascii=False)})
        self._mode = None
        return events

    # Strip markdown code fences (```json ... ```) that models love to wrap JSON in.
    _FENCE_STRIP = re.compile(r"^```(?:json|xml)?\s*\n(.*?)\n```\s*$", re.DOTALL)

    def _fence_stripped(self, s: str) -> str:
        """Fence-stripped, whitespace-trimmed payload (for JSON-syntax probes)."""
        s = (s or "").strip()
        fm = self._FENCE_STRIP.match(s)
        return fm.group(1).strip() if fm else s

    def _parses_as_json(self, cand: str) -> bool:
        """Does this payload parse as JSON, strict OR repaired? Used to gate
        the fuzzy closer ladder: a cut whose prefix doesn't even parse as
        JSON was a truncation at an INNER marker, not the real closer."""
        s = self._fence_stripped(cand)
        for text in (s, _repair_json(s)):
            try:
                _json.loads(text)
                return True
            except (_json.JSONDecodeError, ValueError):
                continue
        return False

    # GLM's natural vocabulary (bank-verified): it says path for file_path,
    # old_str/new_str for old_string/new_string, fname/filename for both
    # file_path and file. Aliases apply ONLY when the target name is a
    # known parameter of the resolved tool and the model's key isn't.
    _ARG_ALIASES: dict[str, tuple[str, ...]] = {
        "file_path": ("path", "fname", "filename", "filepath"),
        "old_string": ("old_str", "old", "original", "search"),
        "new_string": ("new_str", "new", "replacement", "replace_with"),
        "content": ("body", "text", "file_content", "data"),
        "command": ("cmd", "shell_command"),
        "pattern": ("regex", "query"),
    }

    def _normalize_args(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Normalize camelCase argument keys to snake_case when the snake_case
        version matches a known parameter; apply bank-verified natural-word
        aliases (path->file_path, old_str->old_string, ...). Leaves unknown
        keys as-is so the harness can report the error."""
        known = self._params.get(tool_name)
        if not known:
            return args
        result: dict[str, Any] = {}
        # build alias->canonical map for THIS tool's known params
        alias_map: dict[str, str] = {}
        for canonical, aliases in self._ARG_ALIASES.items():
            if canonical in known:
                for a in aliases:
                    alias_map[a] = canonical
        for k, v in args.items():
            if k in known:
                result[k] = v
            elif k in alias_map:
                result[alias_map[k]] = v
            else:
                snake = _camel_to_snake(k)
                result[snake if snake in known else k] = v
        return result

    def _validated(self, name: Any, args: Any) -> dict[str, Any] | None:
        """Shape-check + name-match a parsed call; None if unusable."""
        from .debug import dbg
        if not isinstance(name, str) or not isinstance(args, dict):
            return None
        if self._names:
            match = _find_tool(name, self._names)
            if not match:
                dbg("parser_reject", why=f"unknown tool '{name}'",
                    registered=sorted(self._names))
                return None  # unknown tool — reject, will flush as content
            name = match
        args = self._normalize_args(name, args)
        return {"name": name, "arguments": args}

    def _strict_sentinel(self, payload: str) -> list[dict[str, Any]] | None:
        """Strict-parse a sentinel payload: COMPLETE valid JSON only.
        Used to pick the correct closing marker when the payload contains
        literal sentinels inside string values — a JSON truncated at an
        inner marker never parses here, so the cut yielding complete JSON
        is the real closer. Returns None for anything else."""
        s = payload.strip()
        fm = self._FENCE_STRIP.match(s)
        if fm:
            s = fm.group(1).strip()
        if not s:
            return None
        try:
            obj = _json.loads(s)
        except (_json.JSONDecodeError, ValueError):
            return None
        if not isinstance(obj, dict):
            return None
        args = obj.get("arguments") or obj.get("parameters") or obj.get("args")
        c = self._validated(obj.get("name"), args)
        return [c] if c else None

    def _verb_open(self, tail: str) -> tuple[int, str] | None:
        """Detect a verb-attr XML call opener: <write_file path="..."> — the
        tag names a REGISTERED tool (fuzzy) and it's not an invoke/parameter/
        function_calls wrapper. Returns (start, tag_name)."""
        for m in _VERB_TAG.finditer(tail):
            tag = m.group(1).lower()
            if tag in ("invoke", "parameter", "function_calls", "content",
                       "tool_call", "name", "arguments", "parameter") \
                    or tag.startswith("ml:"):
                continue
            if _find_tool(tag, self._names) or tag in self._names:
                return (m.start(), m.group(1))
        return None

    def _resolve_verb_xml(self, candidate: str) -> list[dict[str, Any]]:
        """Resolve a verb-attr block: <write_file path=...> body </write_file>.

        Attributes become string args; a <content>-tagged body block (or a
        bare body when no attrs carry the payload) becomes a raw string arg
        keyed by the body tag name or 'content'.
        """
        from .debug import dbg
        m = None
        for cand_match in _VERB_TAG.finditer(candidate):
            t = cand_match.group(1).lower()
            if t in ("tool_call", "invoke", "parameter", "function_calls",
                     "content", "body", "text", "name", "arguments") \
                    or t.startswith("ml:"):
                continue  # wrapper/structural tag — look deeper
            if self._names:
                if _find_tool(t, self._names) or t in {n.lower() for n in self._names}:
                    m = cand_match
                    break
            else:
                m = cand_match
                break
        if m is None:
            return []
        tag = m.group(1)
        name = _find_tool(tag, self._names) or tag
        attrs = m.group(2) or ""
        # body = up to the matching close tag
        close = _verb_open_close(tag)
        ci = candidate.find(close, m.end())
        if ci == -1:
            return []
        body = candidate[m.end():ci]
        args: dict[str, Any] = {}
        # attributes: key="value" or key='value' or key=value
        for am in re.finditer(r"([a-zA-Z_][\w-]*)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)", attrs):
            k, v = am.group(1), am.group(2)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            args[k] = v
        # body: a <content> tag inside, or raw body when attrs are empty
        cm = re.search(r"<(content|body|text)>(.*?)</\1>", body, re.S)
        if cm:
            args[cm.group(1)] = cm.group(2)
        elif body.strip() and not args:
            args["content"] = body
        c = self._validated(name, args)
        if c:
            dbg("parser", tier="verb-xml", name=name)
            return [c]
        return []

    def _resolve_native_block(self, block: str) -> list[dict[str, Any]]:
        """Resolve a fenced block (v11 native dialect) into validated calls.

        The BANK census: the model's natural calls arrive as JSON objects or
        ARRAYS of objects (incl. Anthropic-style tool_use entries), or as XML
        invoke blocks. Ladder: strict JSON (obj or array) → repaired JSON →
        anchored v10 (envelope variants) → XML invoke/parameter style →
        XML verb-attr style. None of these run the loose scavenge — a fence
        is a bounded region, so a failed resolution means ordinary code.
        """
        from .debug import dbg
        s = block.strip()
        if not s:
            return []
        # 1) strict JSON — object, array of objects, or tool_use entries
        calls = self._native_json_calls(s)
        if calls:
            return calls

        # 1.5) MULTI-OBJECT fence: several call objects in ONE fence —
        # the model natural parallel-call style. Strict parse
        # fails on two bare objects; split at top-level boundaries and
        # resolve each through this same ladder.
        parts = _split_top_objects(s)
        if len(parts) > 1:
            multi_calls = []
            for o in parts:
                multi_calls.extend(self._resolve_native_block(o) or [])
            if multi_calls:
                return multi_calls
        # 2) repaired JSON
        fixed = _repair_json(s)
        if fixed and fixed != s:
            calls = self._native_json_calls(fixed)
            if calls:
                return calls
        # 3) anchored v10 — envelope variants (tool/input/flat), heredoc raw
        anch = _anchored_extract(s, require_closed=False)
        if anch is not None:
            c = self._validated(anch[0], anch[1])
            if c:
                dbg("parser", tier="native-anchored", name=anch[0])
                return [c]
        # 4) XML invoke/parameter style (also ml:-namespaced, from the bank)
        calls = self._resolve_invoke_xml(s)
        if calls:
            return calls
        # 5) verb-attr XML (bank Write-2): <write_file path=...> — the tag IS
        # the tool name; resolvers skip wrapper tags (tool_call, invoke, ...)
        calls = self._resolve_verb_xml(s)
        if calls:
            return calls
        # 6) inner bash fence (bank Write-1): the model wrapped a bash
        # heredoc fence in prose/XML — that fence IS the command to run.
        # A json fence inside a call region also carries a native call.
        fm = _FENCE_OPEN_RE.search(s)
        if fm:
            ftag = (fm.group(0)[3:] or "").strip()
            fc = _FENCE_CLOSE_RE.search(s, fm.end())
            if fc:
                inner = s[fm.end():fc.start()]
                if ftag in ("bash", "sh", "shell", "console") and inner.strip() and not self._saw_sentinel:
                    stripped = inner.strip(chr(10))
                    c = self._validated("Bash", {"command": stripped})
                    if c:
                        dbg("parser", tier="inner-bash-fence", chars=len(inner))
                        return [c]
                if ftag in ("json", "") and inner.strip():
                    inner_calls = self._native_json_calls(inner.strip())
                    if inner_calls:
                        return inner_calls
        return []

    def _native_json_calls(self, s: str) -> list[dict[str, Any]]:
        """Strict-parse a native JSON block: object, array of call objects,
        or Anthropic-style tool_use entries ({type: tool_use, name, input})."""
        try:
            obj = _json.loads(s)
        except Exception:
            return []
        items = obj if isinstance(obj, list) else [obj]
        calls = []
        for item in items:
            if not isinstance(item, dict):
                continue
            # Anthropic tool_use shape: {type: tool_use, name, input}
            if item.get("type") == "tool_use" and item.get("name"):
                c = self._validated(item.get("name"),
                                    item.get("input") or item.get("arguments"))
                if c:
                    calls.append(c)
                continue
            # plain call object: name/tool key + arguments/parameters/input,
            # or FLAT args at top level
            name = item.get("name") or item.get("tool") or item.get("tool_name")
            if not name:
                continue
            args = (item.get("arguments") or item.get("parameters")
                    or item.get("input"))
            if not isinstance(args, dict):
                # FLAT: every key except the name/envelope keys is an arg
                args = {k: v for k, v in item.items()
                        if k not in ("name", "tool", "tool_name", "type",
                                     "id", "arguments", "parameters", "input")}
            c = self._validated(name, args)
            if c:
                calls.append(c)
        return calls

    def _resolve_invoke_xml(self, s: str) -> list[dict[str, Any]]:
        """Parse XML invoke dialects from the bank:

            <invoke name="X"><parameter name="k">v</parameter></invoke>
            <ml:invoke name="X"><ml:parameter name="k">v</ml:parameter></ml:invoke>

        wrapped in <function_calls> or <ml:function_calls> (or bare). Values
        are RAW text — no unescaping needed, exactly like anchored values.
        """
        calls = []
        # namespace-agnostic: ml:invoke and invoke both match
        inv = re.compile(r"<(?:ml:)?invoke\b[^>]*name=[\'\"]([^\'\"]+)[\'\"][^>]*>")
        params = re.compile(
            r"<(?:ml:)?parameter\b[^>]*name=[\'\"]([^\'\"]+)[\'\"][^>]*>(.*?)</(?:ml:)?parameter>",
            re.S)
        for m in inv.finditer(s):
            name = m.group(1)
            # region = up to the matching close invoke tag (or next invoke)
            region_start = m.end()
            nxt = inv.search(s, region_start)
            close = re.compile(r"</(?:ml:)?invoke>")
            cm = close.search(s, region_start)
            region_end = min(x for x in
                             (nxt.start() if nxt else len(s),
                              cm.start() if cm else len(s)))
            region = s[region_start:region_end]
            args: dict[str, Any] = {}
            for pm in params.finditer(region):
                val = pm.group(2)
                # a value that is itself JSON parses strictly
                try:
                    args[pm.group(1)] = _json.loads(val)
                except Exception:
                    args[pm.group(1)] = val
            c = self._validated(name, args)
            if c:
                calls.append(c)
        return calls

    def _resolve_complete_json(self, payload: str) -> list[dict[str, Any]]:
        """Parse a sentinel payload as complete JSON only (strict, then
        quote/escape-repaired, then v10 anchored raw-region cut). No XML/
        argkey/loose fallbacks — used by flush() on an UNTERMINATED sentinel,
        where deep fuzzy parsing would scavenge calls out of genuinely
        truncated text. The anchored tier runs with require_closed=True so a
        truncated heredoc-style payload still refuses (no half commands)."""
        s = self._fence_stripped(payload)
        if not s:
            return []
        for text in (s, _repair_json(s)):
            try:
                obj = _json.loads(text)
            except (_json.JSONDecodeError, ValueError):
                continue
            calls = []
            for item in (obj if isinstance(obj, list) else [obj]):
                if isinstance(item, dict):
                    c = self._validated(
                        item.get("name"),
                        item.get("arguments") or item.get("parameters")
                        or item.get("args"))
                    if c:
                        calls.append(c)
            if calls:
                return calls
        anch = _anchored_extract(s, require_closed=True)
        if anch is not None:
            c = self._validated(anch[0], anch[1])
            if c:
                return [c]
        return []

    def _resolve_sentinel(self, payload: str) -> list[dict[str, Any]]:
        """Fuzzy-parse the text between <<<GLM_TOOL>>> markers.

        Ladder (first success wins): strict JSON → repaired JSON (unescaped
        quotes / invalid escapes) → anchored raw-region cut (v10: heredocs,
        multi-line commands, python-dict quoting) → XML tag variants →
        loose name+pairs scavenging.  Empty list = total failure (caller
        emits the synthetic _tool_parse_error call).
        """
        from .debug import dbg
        s = payload.strip()
        fm = self._FENCE_STRIP.match(s)
        if fm:
            s = fm.group(1).strip()
        if not s:
            return []
        # 1+2) strict JSON, then repaired JSON — handles the live failure
        # where GLM-5.3 emitted "cd "C:\Users…" with unescaped inner quotes.
        for text in (s, _repair_json(s)):
            try:
                obj = _json.loads(text)
            except (_json.JSONDecodeError, ValueError):
                continue
            calls = []
            for item in (obj if isinstance(obj, list) else [obj]):
                if isinstance(item, dict):
                    c = self._validated(item.get("name"),
                                        item.get("arguments") or item.get("parameters")
                                        or item.get("args"))
                    if c:
                        calls.append(c)
            if calls:
                return calls
        # 3) v10 ANCHORED raw-region cut — the sentinel is TERMINATED, so the
        # emission is complete; string interiors are cut raw between envelope
        # anchors and re-encoded, fixing heredoc-class breakage the repair
        # ladder can't (dozens of simultaneous escape violations).
        anch = _anchored_extract(s, require_closed=False)
        if anch is not None:
            c = self._validated(anch[0], anch[1])
            if c:
                dbg("parser", tier="anchored-v10", name=anch[0])
                return [c]
        # 4) XML variants inside the sentinels (model wrapped tags in markers).
        # <arg_key> payloads must go through the argkey parser FIRST — the
        # generic tag parser "succeeds" with the name but empty arguments.
        if "<arg_key" in s:
            calls = self._resolve_argkey(s)
            if calls:
                return calls
        if "<tool_call" in s or "<|tool_calls_section" in s:
            calls = self._resolve_xml(s)
            if calls:
                return calls
        # 4) <arg_key> tag style
        calls = self._resolve_argkey(s)
        if calls:
            return calls
        # 5) loose scavenging — name-ish key plus any recoverable pairs
        calls = self._resolve_loose(s)
        if calls:
            return calls
        dbg("parser_reject", why="sentinel: all fuzzy strategies failed", raw=s[:300])
        return []

    def _resolve_argkey(self, s: str) -> list[dict[str, Any]]:
        """Parse ``Read<arg_key>file_path</arg_key> "value"`` style payloads."""
        s2 = (s.replace("</arg_value>", " ")
              .replace("</tool_call>", " ")
              .replace("<tool_call>", " ").strip())
        mn = _ARGKEY_NAME.match(s2)
        if not mn:
            return []
        args: dict[str, Any] = {}
        for k, v in _ARGKEY_PAIR.findall(s2[mn.end():]):
            v = v.strip()
            try:
                args[k] = _json.loads(v)
            except (_json.JSONDecodeError, ValueError):
                args[k] = v
        # merge any loose "key": value fragments trailing after the arg_keys
        for k, v in _LOOSE_PAIR.findall(s2[mn.end():]):
            if k not in args:
                try:
                    args[k] = _json.loads(v)
                except (_json.JSONDecodeError, ValueError):
                    args[k] = v.strip('"')
        if not args:
            return []  # no pairs recovered — not really an arg_key payload
        c = self._validated(mn.group(1), args)
        return [c] if c else []

    def _resolve_loose(self, s: str) -> list[dict[str, Any]]:
        """Last resort: scavenge a tool name and whatever pairs survive."""
        mn = _LOOSE_NAME.search(s)
        name = mn.group(1) if mn else None
        if name is None:
            mt = re.match(r"\s*([A-Za-z_][\w.-]*)\s", s)
            name = mt.group(1) if mt else None
        if name is None:
            return []
        args: dict[str, Any] = {}
        for k, v in _LOOSE_PAIR.findall(s):
            if k.lower() in ("name", "tool", "tool_name"):
                continue
            try:
                args[k] = _json.loads(v)
            except (_json.JSONDecodeError, ValueError):
                args[k] = v.strip('"')
        if not args:
            return []
        c = self._validated(name, args)
        return [c] if c else []

    def _resolve_xml(self, tag_text: str) -> list[dict[str, Any]]:
        """Parse a complete ``<tool_call>…</tool_call>`` (or special-token
        section) block into validated calls.  Empty list = not a valid call;
        the caller then flushes the block as content."""
        from .debug import dbg
        mo = _XML_OPEN.search(tag_text)
        mc = _XML_CLOSE.search(tag_text)
        if not mo or not mc or mo.end() > mc.start():
            return []
        inner = tag_text[mo.end(): mc.start()]
        fm = self._FENCE_STRIP.match(inner.strip())
        if fm:
            inner = fm.group(1)
        s = inner.strip()
        # Special-token sections (and some tag bodies) carry a JSON object or
        # array of {name, arguments} — possibly several parallel calls.
        if s.startswith("[") or s.startswith("{"):
            try:
                obj = _json.loads(s)
            except (_json.JSONDecodeError, ValueError) as e:
                dbg("parser_reject", why=f"xml-json body: {e}", raw=tag_text[:300])
                return []
            calls = []
            for item in (obj if isinstance(obj, list) else [obj]):
                if isinstance(item, dict):
                    c = self._validated(item.get("name"),
                                        item.get("arguments") or item.get("parameters"))
                    if c:
                        calls.append(c)
            if calls:
                return calls
            dbg("parser_reject", why="xml-json invalid entries", raw=tag_text[:300])
            return []
        # Tag format: Name key="value" key2="value2" — tolerate the stray
        # </arg_value> fragment GLM-5.2 appends inside the tag body.
        s = s.replace("</arg_value>", " ").strip()
        mn = _XML_NAME.match(s)
        if not mn:
            dbg("parser_reject", why="xml: no tool name", raw=tag_text[:300])
            return []
        name = mn.group(1)
        args: dict[str, Any] = {}
        for k, v in _XML_ARG.findall(s[mn.end():]):
            try:
                args[k] = _json.loads(v)  # numbers / bools / JSON-ish values
            except (_json.JSONDecodeError, ValueError):
                args[k] = v
        c = self._validated(name, args)
        return [c] if c else []

    def _resolve_tool(self, json_str: str) -> dict[str, Any] | None:
        """Try to parse a tool-call JSON; return {name, arguments} or None."""
        from .debug import dbg
        # Strip markdown code fences if present.
        fm = self._FENCE_STRIP.match(json_str)
        if fm:
            json_str = fm.group(1)
        obj = None
        # strict first, then the repaired form (unescaped quotes / invalid
        # escapes) — the same ladder the sentinel path uses.
        for text in (json_str, _repair_json(json_str)):
            try:
                obj = _json.loads(text)
                break
            except (_json.JSONDecodeError, ValueError):
                continue
        if obj is None:
            dbg("parser_reject", why="json: strict+repair both failed", raw=json_str[:300])
            return None
        if not isinstance(obj, dict):
            dbg("parser_reject", why="not a dict", raw=json_str[:300])
            return None
        # Accept "arguments" / "parameters" / "args" as the arguments key.
        args = obj.get("arguments") or obj.get("parameters") or obj.get("args")
        if not isinstance(args, dict) or not args:
            # FLAT/mixed envelope: the args live at top level (the model
            # put command OUTSIDE an empty arguments object — live leak).
            flat = {k: v for k, v in obj.items()
                    if k not in ("name", "tool", "tool_name", "type", "id",
                                 "arguments", "parameters", "args", "input")}
            if flat:
                args = flat
        c = self._validated(obj.get("name"), args)
        if not c:
            dbg("parser_reject", why="name/args shape or unknown tool",
                raw=json_str[:300])
        return c


def _find_tool(name: str, registered: set[str]) -> str | None:
    """Match a model-emitted tool name against the registered set.
    Case-insensitive, and strips common prefixes / suffixes."""
    low = name.lower().strip()
    for r in registered:
        if r.lower() == low:
            return r
        # Also match if the model emits a snake_case or kebab variant.
        if r.lower().replace("_", "").replace("-", "") == low.replace("_", "").replace("-", ""):
            return r
    return None


def _camel_to_snake(name: str) -> str:
    """Convert camelCase to snake_case. Leaves already-snake_case keys unchanged."""
    if not any(c.isupper() for c in name):
        return name
    s1 = re.sub(r'(.)([A-Z][a-z]+)', r'\1_\2', name)
    return re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', s1).lower()


# ---------------------------------------------------------------------------
# tool‑result wrapping
# ---------------------------------------------------------------------------

def fold_tool_results(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Fold ``role: "tool"`` messages into user turns, and render assistant
    ``tool_calls`` as visible protocol JSON so the model remembers its own calls.

    The upstream drops ``tool_calls`` from assistant messages and ignores
    ``role: "system"``.  Without this, the model sees a blank assistant turn
    followed by a dangling tool result — it has no memory of calling anything
    and the agent loop cannot continue past turn 1.
    """
    out: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role", "")
        if role == "tool":
            result = m.get("content", "")
            tool_call_id = m.get("tool_call_id", "")
            block = (
                f"\n\n## Tool result ({tool_call_id})\n{result}"
                "\n\n(Continue: emit your next tool call in your natural "
                "style — fenced JSON or an XML invoke block — or write your "
                "final answer if done.)"
            )
            if out and out[-1].get("role") == "user":
                out[-1] = dict(out[-1])
                out[-1]["content"] = (out[-1].get("content") or "") + block
            else:
                out.append({"role": "user", "content": block.strip()})
        elif role == "assistant" and m.get("tool_calls"):
            # Render the model's own calls in the NATIVE fenced-JSON style —
            # the upstream drops the tool_calls field, so the model would otherwise
            # have no memory of what it did, and seeing its own natural format in
            # history reinforces it for the next turn.
            calls: list[str] = []
            for tc in m["tool_calls"]:
                fn = (tc or {}).get("function") or {}
                try:
                    args = _json.loads(fn.get("arguments") or "{}")
                except (_json.JSONDecodeError, ValueError, TypeError):
                    args = {"_raw": str(fn.get("arguments"))}
                calls.append(
                    _json.dumps(
                        {"name": fn.get("name", ""), "arguments": args},
                        ensure_ascii=False) + "\n")
            rendered = "```json\n" + "\n".join(calls) + "\n```"
            content = (m.get("content") or "").strip()
            m2 = dict(m)
            m2["content"] = (content + "\n" + rendered).strip() if content else rendered
            m2.pop("tool_calls", None)
            out.append(m2)
        else:
            out.append(dict(m))
    return out