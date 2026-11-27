#!/usr/bin/env python3
"""
End-to-end PROOF that a browser-minted captcha_verify_param works against
chat.z.ai's real glm-4.7 guest completion endpoint.

Steps:
  (a) mint a fresh captcha_verify_param via CaptchaWorker (headless browser)
  (b) fetch a guest token (GET /api/v1/auths/)
  (c) build a signed glm-4.7 completion request for "what is 2+2?"
  (d) stream the SSE response
  (e) assert glm-4.7 actually answered (phase:"answer" deltas containing "4")

The full streamed SSE is saved to _captcha_proof.txt.
"""

import asyncio
import json
import sys
import time
import uuid

import httpx

sys.path.insert(0, "/home/damnu/glm2api")
import captcha_worker as cw

# signature reproducer (verified)
sys.path.insert(0, "/tmp")
import glm_sign

UA = cw.UA
BASE = "https://chat.z.ai"
FE_VERSION = "prod-fe-1.1.66"
PROOF_PATH = "/home/damnu/glm2api/_captcha_proof.txt"


def get_guest_token() -> tuple[str, str]:
    r = httpx.get(f"{BASE}/api/v1/auths/", headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    j = r.json()
    return j["token"], j["id"]


def build_query(timestamp: int, request_id: str, user_id: str, token: str) -> str:
    """Mirror chat.z.ai's URLSearchParams({...i, ...o}) fingerprint query.

    i = {timestamp, requestId, user_id}
    o = {version, platform, token, user_agent, language, languages, timezone,
         cookie_enabled, screen/viewport metrics, current_url, ...}
    then `&signature_timestamp=<ts>` is appended.
    Only a subset is strictly enforced server-side; we send a faithful browser-
    like set with all consistent values.
    """
    from urllib.parse import urlencode

    params = {
        # i (signed set)
        "timestamp": str(timestamp),
        "requestId": request_id,
        "user_id": user_id,
        # o (fingerprint)
        "version": "0.0.1",
        "platform": "web",
        "token": token,
        "user_agent": UA,
        "language": "en-US",
        "languages": "en-US,en",
        "timezone": "America/New_York",
        "cookie_enabled": "true",
        "screen_width": "1280",
        "screen_height": "800",
        "screen_resolution": "1280x800",
        "viewport_height": "800",
        "viewport_width": "1280",
        "viewport_size": "1280x800",
        "color_depth": "24",
        "pixel_ratio": "1",
        "current_url": f"{BASE}/",
        "pathname": "/",
        "search": "",
        "hash": "",
        "host": "chat.z.ai",
        "hostname": "chat.z.ai",
        "protocol": "https:",
        "referrer": "",
        "title": "Z.ai Chat",
        "timezone_offset": "300",
        "max_touch_points": "0",
        "is_mobile": "false",
        "is_touch": "false",
        "browser_name": "Chrome",
        "os_name": "Windows",
    }
    q = urlencode(params)
    q += f"&signature_timestamp={timestamp}"
    return q


async def main():
    log_lines = []

    def log(msg):
        print(msg)
        log_lines.append(msg)

    log("=" * 70)
    log("GLM2API CAPTCHA END-TO-END PROOF")
    log("=" * 70)

    # (a) mint param
    t0 = time.monotonic()
    worker = cw.CaptchaWorker(headless=True)
    await worker.start()
    log(f"[a] warm browser up in {time.monotonic()-t0:.2f}s")
    tm = time.monotonic()
    param = await worker.mint()
    log(f"[a] minted captcha_verify_param in {time.monotonic()-tm:.2f}s")
    log(f"    decoded = {json.dumps(cw.decode_param(param))}")
    await worker.stop()

    # (b) guest token
    token, user_id = get_guest_token()
    log(f"[b] guest token user_id={user_id}")

    # (c) build signed request
    ts = int(time.time() * 1000)
    request_id = str(uuid.uuid4())
    prompt = "what is 2+2?"

    sorted_payload = glm_sign.build_sorted_payload(ts, request_id, user_id)
    signature = glm_sign.sign(sorted_payload, prompt, ts)
    log(f"[c] ts={ts} requestId={request_id}")
    log(f"    X-Signature={signature}")

    query = build_query(ts, request_id, user_id, token)
    url = f"{BASE}/api/v2/chat/completions?{query}"

    chat_id = str(uuid.uuid4())
    msg_id = str(uuid.uuid4())
    body = {
        "stream": True,
        "model": "glm-4.7",
        "messages": [{"role": "user", "content": prompt}],
        "params": {},
        "features": {"enable_thinking": False},
        "chat_id": chat_id,
        "id": msg_id,
        "captcha_verify_param": param,
    }

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept-Language": "en-US",
        "X-FE-Version": FE_VERSION,
        "X-Region": "overseas",
        "X-Signature": signature,
        "User-Agent": UA,
        "Accept": "text/event-stream",
        "Origin": BASE,
        "Referer": f"{BASE}/",
    }

    # (d) stream
    #
    # SSE shape (chat:completion): the model first emits delta_content with
    # phase:"answer", then continuation text arrives as edit_content (the GLM
    # "edit" streaming mechanism). We accumulate both delta_content and
    # edit_content to reconstruct the full answer.
    log("[d] streaming POST /api/v2/chat/completions ...")
    answer_text = []
    full_sse = []
    status = None
    async with httpx.AsyncClient(timeout=60) as client:
        async with client.stream("POST", url, headers=headers,
                                 content=json.dumps(body)) as resp:
            status = resp.status_code
            log(f"    HTTP {status}")
            async for line in resp.aiter_lines():
                if not line:
                    continue
                full_sse.append(line)
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload in ("[DONE]", ""):
                        continue
                    try:
                        obj = json.loads(payload)
                    except Exception:
                        continue
                    data = obj.get("data", obj)
                    if not isinstance(data, dict):
                        continue
                    # the actual model answer is in delta_content (phase answer)
                    # and the follow-on edit_content deltas
                    for key in ("delta_content", "edit_content"):
                        chunk = data.get(key)
                        if chunk:
                            answer_text.append(chunk)

    answer = "".join(answer_text)
    log("")
    log("=" * 70)
    log(f"[e] HTTP status: {status}")
    log(f"[e] glm-4.7 ANSWER phase text: {answer!r}")
    ok = status == 200 and "4" in answer
    log(f"[e] END-TO-END SUCCESS: {ok}")
    log("=" * 70)

    # save proof
    with open(PROOF_PATH, "w") as f:
        f.write("\n".join(log_lines))
        f.write("\n\n" + "=" * 70 + "\nRAW STREAMED SSE\n" + "=" * 70 + "\n")
        f.write("\n".join(full_sse))
    print(f"\n[proof] full SSE + log written to {PROOF_PATH}")
    return ok


if __name__ == "__main__":
    ok = asyncio.run(main())
    sys.exit(0 if ok else 1)
