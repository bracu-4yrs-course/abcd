# Decisive vision test: opaque-URL image (upload blue square to catbox, random
# filename), then ask models with URL as PLAIN TEXT. No URL leakage possible.
import json
import struct
import time
import urllib.request
import uuid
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


PNG = make_png((0, 80, 255))  # BLUE

# --- anonymous upload to catbox (opaque random filename) ---
boundary = uuid.uuid4().hex
fname = uuid.uuid4().hex[:10] + ".png"
body = b""
body += ("--%s\r\nContent-Disposition: form-data; name=\"reqtype\"\r\n\r\nfileupload\r\n"
         % boundary).encode()
body += ("--%s\r\nContent-Disposition: form-data; name=\"fileToUpload\"; "
         "filename=\"%s\"\r\nContent-Type: image/png\r\n\r\n"
         % (boundary, fname)).encode() + PNG + ("\r\n--%s--\r\n" % boundary).encode()
req = urllib.request.Request(
    "https://catbox.moe/user/api.php", data=body, method="POST",
    headers={"Content-Type": "multipart/form-data; boundary=" + boundary,
             "User-Agent": "Mozilla/5.0"})
try:
    URL = urllib.request.urlopen(req, timeout=60).read().decode().strip()
    print("uploaded:", URL)
except Exception as e:
    print("catbox upload failed:", e)
    raise SystemExit(1)

if not URL.startswith("http"):
    print("unexpected upload response:", URL[:200])
    raise SystemExit(1)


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


Q = ("Look at this image: " + URL +
     " -- What solid color fills it? One word. If you cannot view it, say CANNOT.")
ask("GLM-5v-Turbo", Q)
ask("x-preview-l", Q)
