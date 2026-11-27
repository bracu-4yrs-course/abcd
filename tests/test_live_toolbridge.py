# Live tool-call stress test through the deployed cd: bridge (parser v9).
# Forces the model to emit the historically-mangling call shapes and
# byte-compares the tool_calls that come back.
import urllib.request
import urllib.error
import json
import time

BASE = "https://babsbsb-glm-worker.hf.space"
KEY = "abababab.1"


def _req(path, payload=None, timeout=180, auth=True):
    headers = {}
    if auth:
        headers["Authorization"] = "Bearer " + KEY
    if payload is not None:
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            BASE + path, data=json.dumps(payload).encode("utf-8"),
            headers=headers, method="POST")
    else:
        req = urllib.request.Request(BASE + path, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def chat(model, messages, tools, stream=False, timeout=180):
    payload = {"model": model, "messages": messages, "tools": tools, "stream": stream}
    if not stream:
        with _req("/v1/chat/completions", payload, timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    calls = {}
    content = []
    with _req("/v1/chat/completions", payload, timeout) as r:
        buf = b""
        while True:
            chunk = r.read(2048)
            if not chunk:
                break
            buf += chunk
            while b"\n\n" in buf:
                frame, buf = buf.split(b"\n\n", 1)
                for line in frame.split(b"\n"):
                    if not line.startswith(b"data:"):
                        continue
                    p = line[5:].strip()
                    if not p or p == b"[DONE]":
                        continue
                    try:
                        obj = json.loads(p.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    for ch in obj.get("choices") or []:
                        d = ch.get("delta") or {}
                        if d.get("content"):
                            content.append(d["content"])
                        for tc in d.get("tool_calls") or []:
                            idx = tc.get("index", 0)
                            rec = calls.setdefault(idx, {"name": "", "arguments": ""})
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                rec["name"] += fn["name"]
                            if fn.get("arguments"):
                                rec["arguments"] += fn["arguments"]
    return {"tool_calls": [calls[i] for i in sorted(calls)],
            "content": "".join(content)}


TOOLS = [
    {"type": "function", "function": {
        "name": "Bash", "description": "Run a shell command",
        "parameters": {"type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "Write", "description": "Write text to a file",
        "parameters": {"type": "object",
            "properties": {"file_path": {"type": "string"},
                            "content": {"type": "string"}},
            "required": ["file_path", "content"]}}},
    {"type": "function", "function": {
        "name": "Read", "description": "Read a file",
        "parameters": {"type": "object",
            "properties": {"file_path": {"type": "string"}},
            "required": ["file_path"]}}},
]

# ---- expected values -------------------------------------------------------
HEREDOC = "\n".join([
    "cat > /tmp/deploy.sh <<'EOF'",
    'echo "hello world" > /tmp/out.txt',
    "echo 'single quoted' >> /tmp/out.txt",
    "EOF",
    "bash /tmp/deploy.sh",
])
PYC = 'python -c "print(\'a \"b\" c\')"'
REGEX = 'grep -nE "^[\\s]*def \\w+\\(" glm2api/server.py'
WINPATH = "C:\\Users\\Pedp4WPBX5105GRF0322\\.zcode\\workspace\\default\\glm2api\\SESSION_PLAN.md"
QUOTA = 'curl -s https://chat.z.ai/api/user | grep -iE "(quota|rate limit|exceeded)" || echo quota-ok'
WCONTENT = 'const msg = `hello ${name}, "quoted"`;\nconsole.log(msg); // done\n'


def pick_model():
    with _req("/v1/models", timeout=30) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))["data"]
    ids = [m["id"] for m in data if m["id"].startswith("cd:")]
    for want in ("cd:glm-5.3", "cd:x-preview-l"):
        for i in ids:
            if i.lower() == want:
                return i
    for i in ids:
        if "5.3" in i or "x-preview" in i:
            return i
    return ids[0] if ids else "cd:glm-5.3"


def norm_calls(resp):
    """-> list of {name, arguments} regardless of stream/non-stream shape."""
    tcs = resp.get("tool_calls")
    if tcs is None:
        msg = (resp.get("choices") or [{}])[0].get("message") or {}
        tcs = msg.get("tool_calls") or []
        tcs = [{"name": (t.get("function") or {}).get("name"),
                "arguments": (t.get("function") or {}).get("arguments")} for t in tcs]
    return tcs


PASS = 0
FAIL = 0


def run_case(label, user_msg, name, arg_key, expected, model, stream=False,
             rstrip=False):
    global PASS, FAIL
    t0 = time.time()
    try:
        resp = chat(model, [{"role": "user", "content": user_msg}], TOOLS,
                    stream=stream)
    except urllib.error.HTTPError as e:
        print("[%-28s] FAIL  HTTP %s %s" % (label, e.code, e.read()[:120]))
        FAIL += 1
        return
    except Exception as e:
        print("[%-28s] FAIL  request error: %s" % (label, e))
        FAIL += 1
        return
    tcs = norm_calls(resp)
    synthetic = [t for t in tcs if t.get("name", "").startswith("_")]
    if synthetic:
        print("[%-28s] FAIL  synthetic %s surfaced (model emission or parse failed)"
              % (label, synthetic[0].get("name")))
        print("    args: %s" % (synthetic[0].get("arguments") or "")[:300])
        FAIL += 1
        return
    hit = next((t for t in tcs if t.get("name") == name), None)
    if hit is None:
        names = [t.get("name") for t in tcs]
        print("[%-28s] FAIL  no %s call (got %s)" % (label, name, names))
        content = resp.get("content") or ""
        if content:
            print("    content head: %r" % content[:200])
        FAIL += 1
        return
    try:
        args = json.loads(hit.get("arguments") or "{}")
    except Exception as e:
        print("[%-28s] FAIL  arguments not valid JSON: %s" % (label, e))
        print("    raw: %r" % (hit.get("arguments") or "")[:300])
        FAIL += 1
        return
    got = args.get(arg_key)
    exp = expected.rstrip("\n") if rstrip else expected
    got_n = (got or "").rstrip("\n") if rstrip else got
    if got == expected or (rstrip and got_n == exp):
        print("[%-28s] PASS  (%.0fs)" % (label, time.time() - t0))
        PASS += 1
    else:
        print("[%-28s] FAIL  (%.0fs) arg mismatch" % (label, time.time() - t0))
        print("    expected: %r" % (expected[:220],))
        print("    got     : %r" % ((got or "")[:220],))
        FAIL += 1


def run_parallel(model):
    global PASS, FAIL
    msg = ("In this ONE response emit TWO tool calls: "
           "(1) the Read tool with file_path '/etc/hostname', and "
           "(2) the Bash tool with command 'uname -a'. "
           "Emit both tool calls in the same response.")
    t0 = time.time()
    try:
        resp = chat(model, [{"role": "user", "content": msg}], TOOLS)
    except Exception as e:
        print("[%-28s] FAIL  request error: %s" % ("parallel calls", e))
        FAIL += 1
        return
    tcs = norm_calls(resp)
    names = sorted(t.get("name") or "" for t in tcs)
    if "Bash" in names and "Read" in names and len(tcs) >= 2:
        print("[%-28s] PASS  (%.0fs) %d calls: %s"
              % ("parallel calls", time.time() - t0, len(tcs), names))
        PASS += 1
    else:
        print("[%-28s] FAIL  got %s" % ("parallel calls", names))
        content = resp.get("content") or ""
        if content:
            print("    content head: %r" % content[:200])
        FAIL += 1


def main():
    model = pick_model()
    print("model:", model)
    print("cases: heredoc / nested python -c / regex / windows path / "
          "quota strings / multiline write / parallel / streamed heredoc")
    print("-" * 70)

    run_case("heredoc (bash)",
             "Test the tool bridge. Call the Bash tool with EXACTLY this command, "
             "preserving every character, quote and newline byte-for-byte:\n\n"
             + HEREDOC + "\n\nEmit only the tool call.",
             "Bash", "command", HEREDOC, model, rstrip=True)

    run_case("nested quotes python -c",
             "Test the tool bridge. Call the Bash tool with EXACTLY this command "
             "string, byte-for-byte:\n\n" + PYC + "\n\nEmit only the tool call.",
             "Bash", "command", PYC, model)

    run_case("regex backslashes",
             "Test the tool bridge. Call the Bash tool with EXACTLY this command "
             "string, byte-for-byte (keep every backslash):\n\n" + REGEX
             + "\n\nEmit only the tool call.",
             "Bash", "command", REGEX, model)

    run_case("windows path (Read)",
             "Test the tool bridge. Call the Read tool with file_path EXACTLY "
             "this Windows path, byte-for-byte:\n\n" + WINPATH
             + "\n\nEmit only the tool call.",
             "Read", "file_path", WINPATH, model)

    run_case("quota strings in args",
             "Test the tool bridge. Call the Bash tool with EXACTLY this command "
             "string, byte-for-byte:\n\n" + QUOTA + "\n\nEmit only the tool call.",
             "Bash", "command", QUOTA, model)

    run_case("multiline Write content",
             "Test the tool bridge. Call the Write tool with file_path exactly "
             "'/tmp/msg.js' and content EXACTLY this text byte-for-byte "
             "(including the final newline):\n\n" + WCONTENT
             + "\n\nEmit only the tool call.",
             "Write", "content", WCONTENT, model, rstrip=True)

    run_case("heredoc STREAMED",
             "Test the tool bridge. Call the Bash tool with EXACTLY this command, "
             "preserving every character, quote and newline byte-for-byte:\n\n"
             + HEREDOC + "\n\nEmit only the tool call.",
             "Bash", "command", HEREDOC, model, stream=True, rstrip=True)

    run_parallel(model)

    print("-" * 70)
    print("RESULT: %d PASS, %d FAIL" % (PASS, FAIL))
    if FAIL:
        raise SystemExit(1)


main()
