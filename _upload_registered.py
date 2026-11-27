# Get a registered T001 token from the Space's admin API, then test:
# 1. POST /api/v1/files/ upload with a REGISTERED token
# 2. if upload works: completion with {type:image_url, image_url:{url: <file id>}}
import base64
import json
import struct
import urllib.request
import uuid
import zlib

BASE = "https://babsbsb-glm-worker.hf.space"
ADMIN_PW = "abababab.1"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"}

# --- admin login -> session cookie ---
req = urllib.request.Request(
    BASE + "/admin/api/login",
    data=json.dumps({"password": ADMIN_PW}).encode(), method="POST",
    headers={"Content-Type": "application/json"})
resp = urllib.request.urlopen(req, timeout=30)
cookie = resp.headers.get("Set-Cookie", "").split(";")[0]
print("admin login:", resp.status, "cookie:", cookie[:20] + "...")

# --- accounts list -> a token ---
req = urllib.request.Request(BASE + "/admin/api/status",
                             headers={"Cookie": cookie})
st = json.loads(urllib.request.urlopen(req, timeout=30).read())
accts = st.get("accounts") or []
active = [a for a in accts if a.get("status") == "active"]
print("accounts:", len(accts), "active:", len(active))
if not active:
    raise SystemExit("no active accounts")

# The safe listing may not include tokens — use the debug log instead? No:
# pull one via the accounts detail if present, else print keys to see shape.
print("account keys:", sorted(active[0].keys()))
tok = active[0].get("token")
if not tok:
    # try the tokens endpoint variants
    for path in ("/admin/api/accounts", "/admin/api/tokens"):
        try:
            req = urllib.request.Request(BASE + path, headers={"Cookie": cookie})
            d = json.loads(urllib.request.urlopen(req, timeout=30).read())
            print(path, "->", str(d)[:200])
        except Exception as e:
            print(path, "failed:", e)
    raise SystemExit("no token in listing")
print("registered token:", tok[:20] + "...")


# --- upload with registered token ---
def make_png(rgb, size=64):
    def chunk(typ, data):
        c = typ + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xffffffff)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + bytes(rgb) * size for _ in range(size))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = make_png((255, 0, 0))
boundary = uuid.uuid4().hex
body = (("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
         "filename=\"red.png\"\r\nContent-Type: image/png\r\n\r\n"
         % boundary).encode() + PNG + ("\r\n--%s--\r\n" % boundary).encode())
req = urllib.request.Request(
    "https://chat.z.ai/api/v1/files/", data=body, method="POST",
    headers={**UA, "Authorization": "Bearer " + tok,
             "Accept": "application/json",
             "Content-Type": "multipart/form-data; boundary=" + boundary,
             "Origin": "https://chat.z.ai", "Referer": "https://chat.z.ai/"})
try:
    resp = urllib.request.urlopen(req, timeout=60)
    print("UPLOAD HTTP", resp.status)
    print(resp.read().decode("utf-8", "replace")[:600])
except urllib.error.HTTPError as e:
    print("UPLOAD HTTP", e.code)
    print(e.read().decode("utf-8", "replace")[:600])
