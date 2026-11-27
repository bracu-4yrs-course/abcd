# Vision E2E, STREAMING + 300s timeout — see where it stalls.
import base64
import json
import struct
import time
import urllib.request
import zlib

BASE = "https://babsbsb-glm-worker.hf.space"
KEY = "abababab.1"


def make_png(rgb, size=64):
    def chunk(typ, data):
        c = typ + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


B64 = base64.b64encode(make_png((255, 0, 0))).decode()
payload = {
    "model": "cd:x-preview-l",
    "stream": True,
    "messages": [{
        "role": "user",
        "content": [
            {"type": "text", "text": "What solid color is this image? Answer with one word."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + B64}},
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
    print("HTTP", resp.status, "headers in %.0fs" % (time.time() - t0))
    buf = b""
    content = []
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
                for ch in obj.get("choices") or []:
                    d = ch.get("delta") or {}
                    if d.get("content"):
                        content.append(d["content"])
                if "error" in obj:
                    print("ERROR chunk:", json.dumps(obj["error"])[:300])
    print("total %.0fs  answer: %r" % (time.time() - t0, "".join(content)[:200]))
except Exception as e:
    print("FAILED at %.0fs: %s" % (time.time() - t0, e))
