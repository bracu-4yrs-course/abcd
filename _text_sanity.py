import json
import time
import urllib.request

BASE = "https://babsbsb-glm-worker.hf.space"
KEY = "abababab.1"


def ask(model, content, timeout=120):
    payload = {"model": model, "stream": False,
               "messages": [{"role": "user", "content": content}]}
    req = urllib.request.Request(
        BASE + "/v1/chat/completions",
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": "Bearer " + KEY,
                 "Content-Type": "application/json"})
    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        obj = json.loads(resp.read().decode("utf-8", "replace"))
        msg = (obj.get("choices") or [{}])[0].get("message") or {}
        print("[%s] %.0fs answer: %r" % (model, time.time() - t0,
                                          (msg.get("content") or "")[:150]))
        if obj.get("error"):
            print("   error:", obj["error"])
    except Exception as e:
        print("[%s] %.0fs FAILED: %s" % (model, time.time() - t0, e))


ask("x-preview-l", "Say OK and nothing else.")
ask("cd:x-preview-l", "Say OK and nothing else.")
