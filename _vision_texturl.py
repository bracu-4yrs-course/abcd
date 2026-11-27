# Test: image URL as PLAIN TEXT content (no image_url part) — 3 shapes:
# 1. GLM-5v-Turbo with URL as text
# 2. x-preview-l (vision per docs) with URL as text
# 3. x-preview-l with URL as text + explicit ask to look at it
import json
import time
import urllib.request

BASE = "https://babsbsb-glm-worker.hf.space"
KEY = "abababab.1"
IMG = "https://www.google.com/images/branding/googlelogo/1x/googlelogo_color_272x92dp.png"


def ask(model, text, timeout=180):
    payload = {"model": model, "stream": True,
               "messages": [{"role": "user", "content": text}]}
    req = urllib.request.Request(
        BASE + "/v1/chat/completions",
        data=json.dumps(payload).encode(), method="POST",
        headers={"Authorization": "Bearer " + KEY,
                 "Content-Type": "application/json"})
    t0 = time.time()
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        buf = b""
        content = []
        err = None
        while True:
            chunk = resp.read(1024)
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
                    if "error" in obj:
                        err = obj["error"]
                    for ch in obj.get("choices") or []:
                        d = ch.get("delta") or {}
                        if d.get("content"):
                            content.append(d["content"])
        print("[%s] %.0fs answer: %r err=%s"
              % (model, time.time() - t0, "".join(content)[:250], err))
    except Exception as e:
        print("[%s] FAILED at %.0fs: %s" % (model, time.time() - t0, e))


Q1 = "Look at this image: " + IMG + " -- What brand logo is it? A few words."
ask("GLM-5v-Turbo", Q1)
ask("x-preview-l", Q1)
