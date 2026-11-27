# Vision E2E: image_url content part through the deployed cd: proxy.
import base64
import json
import struct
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


PNG = make_png((255, 0, 0))
B64 = base64.b64encode(PNG).decode()

payload = {
    "model": "cd:x-preview-l",
    "messages": [{
        "role": "user",
        "content": [
            {"type": "text", "text": "What solid color is this image? Answer with one word."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + B64}},
        ],
    }],
    "stream": False,
}
req = urllib.request.Request(
    BASE + "/v1/chat/completions",
    data=json.dumps(payload).encode(), method="POST",
    headers={"Authorization": "Bearer " + KEY, "Content-Type": "application/json"})
try:
    resp = urllib.request.urlopen(req, timeout=180)
    obj = json.loads(resp.read().decode("utf-8", "replace"))
    msg = (obj.get("choices") or [{}])[0].get("message") or {}
    print("HTTP", resp.status)
    print("answer:", repr((msg.get("content") or "")[:300]))
    if obj.get("error"):
        print("error:", obj["error"])
except urllib.error.HTTPError as e:
    print("HTTP", e.code)
    print(e.read().decode("utf-8", "replace")[:400])
