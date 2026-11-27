# Vision probe: does chat.z.ai v2 accept OpenAI-style image_url parts?
# Sends a tiny solid-color PNG and asks the model what color it sees.
import asyncio
import base64
import json
import struct
import sys
import time
import urllib.parse
import urllib.request
import uuid
import zlib

sys.path.insert(0, ".")
from glm2api.config import settings
from glm2api.signing import sign_request
from glm2api.zai_client import build_fingerprint_query, iter_sse_objects, user_id_of


def make_png(rgb, size=64):
    def chunk(typ, data):
        c = typ + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = make_png((255, 0, 0))  # solid RED
B64 = base64.b64encode(PNG).decode()
print("png bytes:", len(PNG), "b64 len:", len(B64))

UA = settings.user_agent
req = urllib.request.Request("https://chat.z.ai/api/v1/auths/",
                             headers={"User-Agent": UA, "Accept": "application/json"})
TOKEN = json.loads(urllib.request.urlopen(req, timeout=30).read())["token"]
print("guest token ok")


def try_vision(model, with_image=True):
    uid = user_id_of(TOKEN)
    ts = int(time.time() * 1000)
    request_id = str(uuid.uuid4())
    parts = [{"type": "text", "text": "What color is this image? One word answer."}]
    if with_image:
        parts.append({"type": "image_url",
                      "image_url": {"url": "data:image/png;base64," + B64}})
    messages = [{"role": "user", "content": parts}]
    prompt = "What color is this image? One word answer."
    sig = sign_request(prompt, request_id, uid, ts)
    query = build_fingerprint_query(TOKEN, uid, ts, request_id)
    body = {
        "stream": True, "model": model, "messages": messages,
        "signature_prompt": prompt, "params": {}, "extra": {},
        "features": {"image_generation": False, "web_search": False,
                     "auto_web_search": False, "preview_mode": True,
                     "flags": [], "vlm_tools_enable": False,
                     "vlm_web_search_enable": False, "vlm_website_mode": False,
                     "enable_thinking": False},
        "variables": {}, "chat_id": str(uuid.uuid4()), "id": str(uuid.uuid4()),
        "background_tasks": {"title_generation": False, "tags_generation": False},
    }
    url = "https://chat.z.ai/api/v2/chat/completions?" + urllib.parse.urlencode(query)
    headers = {
        "Authorization": "Bearer " + TOKEN, "Content-Type": "application/json",
        "Accept": "*/*", "X-FE-Version": settings.fe_version,
        "X-Region": settings.region, "X-Signature": sig,
        "User-Agent": UA, "Origin": "https://chat.z.ai",
        "Referer": "https://chat.z.ai/",
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers=headers, method="POST")
    try:
        resp = urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        print("[%s image=%s] HTTP %s: %s" % (model, with_image, e.code,
              e.read().decode("utf-8", "replace")[:300]))
        return
    def sync_collect():
        text = ""
        err = None
        buf = b""
        while True:
            chunk = resp.read(2048)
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
                    if obj.get("type") != "chat:completion":
                        continue
                    data = obj.get("data") or {}
                    if data.get("error"):
                        err = data["error"]
                    if data.get("delta_content"):
                        text += data["delta_content"]
        return text, err
    text, err = sync_collect()
    print("[%s image=%s] answer: %r  err=%s" % (model, with_image, text[:200], err))


try_vision("x-preview-l", with_image=True)
try_vision("glm-5.3", with_image=True)
try_vision("x-preview-l", with_image=False)  # control: text-only sanity
