# Test DIRECT https image URL through the proxy (no upload, no data URI).
import json
import time
import urllib.request

BASE = "https://babsbsb-glm-worker.hf.space"
KEY = "abababab.1"
IMG = "https://www.google.com/images/branding/googlelogo/1x/googlelogo_color_272x92dp.png"

payload = {
    "model": "GLM-5v-Turbo",
    "stream": True,
    "messages": [{
        "role": "user",
        "content": [
            {"type": "text", "text": "What brand logo is in this image? Answer in a few words."},
            {"type": "image_url", "image_url": {"url": IMG}},
        ],
    }],
}
req = urllib.request.Request(
    BASE + "/v1/chat/completions",
    data=json.dumps(payload).encode(), method="POST",
    headers={"Authorization": "Bearer " + KEY,
             "Content-Type": "application/json"})
t0 = time.time()
try:
    resp = urllib.request.urlopen(req, timeout=300)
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
    print("%.0fs answer: %r err=%s" % (time.time() - t0,
                                       "".join(content)[:200], err))
except Exception as e:
    print("FAILED at %.0fs: %s" % (time.time() - t0, e))
