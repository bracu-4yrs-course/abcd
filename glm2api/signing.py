"""chat.z.ai request signing.

Reverse-engineered from the prod frontend bundle (prod-fe-1.1.66), functions
``dre()`` and ``fre()``.  The ``X-Signature`` header on POST /api/v2/chat/completions
is a *double* HMAC-SHA256:

    m   = floor(signature_timestamp_ms / 300_000)          # 5-minute bucket
    key = HMAC_SHA256(SECRET, str(m)).hexdigest()          # 64-hex, used as ASCII key
    msg = sortedPayload + "|" + base64(utf8(prompt)) + "|" + str(ts)
    sig = HMAC_SHA256(key, msg).hexdigest()

``sortedPayload`` is built from exactly three fields — requestId, timestamp,
user_id — as ``"k,v,k,v,..."`` with keys in ascending order:

    "requestId,<uuid>,timestamp,<ms>,user_id,<jwt id>"

``prompt`` is the trimmed text of the current (last) user message — the same value
that is sent as ``signature_prompt`` in the request body.

Verified bit-for-bit against a real browser capture
(prompt "hey", ts 1781799286793 -> 3f4b979e...).
"""

from __future__ import annotations

import base64
import hashlib
import hmac

# Static secret, decoded from the obfuscated bundle string Lc(350,"qbN@").
# NOT a template — floor(ts/300000) is the *message* of the first HMAC, not a
# substitution into this string.
_SECRET = "key-@@@@)))()((9))-xxxx&&&%%%%%"

_BUCKET_MS = 5 * 60 * 1000


def _hmac_sha256_hex(key: str | bytes, msg: str | bytes) -> str:
    if isinstance(key, str):
        key = key.encode("utf-8")
    if isinstance(msg, str):
        msg = msg.encode("utf-8")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def build_sorted_payload(timestamp_ms: int, request_id: str, user_id: str) -> str:
    """Reproduce dre()'s sortedPayload: entries of {requestId,timestamp,user_id}
    sorted by key, flattened to 'k,v' segments and comma-joined."""
    fields = {
        "requestId": request_id,
        "timestamp": str(timestamp_ms),
        "user_id": user_id,
    }
    flat: list[str] = []
    for key in sorted(fields):  # ascii sort == localeCompare for these keys
        flat.append(key)
        flat.append(fields[key])
    return ",".join(flat)


def sign(sorted_payload: str, prompt: str, timestamp_ms: int) -> str:
    """Return the 64-hex X-Signature for a request."""
    p = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    msg = f"{sorted_payload}|{p}|{timestamp_ms}"
    bucket = int(timestamp_ms) // _BUCKET_MS
    derived_key = _hmac_sha256_hex(_SECRET, str(bucket))
    return _hmac_sha256_hex(derived_key, msg)


def sign_request(prompt: str, request_id: str, user_id: str, timestamp_ms: int) -> str:
    """Convenience: build sortedPayload and sign in one call."""
    sp = build_sorted_payload(timestamp_ms, request_id, user_id)
    return sign(sp, prompt, timestamp_ms)


if __name__ == "__main__":
    # Oracle from a real captured request.
    ts = 1781799286793
    rid = "be20544a-11a2-4abe-a456-8f4e0254ca77"
    uid = "05b5fbbf-bc5c-4656-966c-f5345f00c662"
    got = sign_request("hey", rid, uid, ts)
    exp = "3f4b979ebc5fdd67567901d5ad20d0710ece40662e6d4daf658780a80e24b5e2"
    print("signature:", got)
    print("expected :", exp)
    print("MATCH    :", got == exp)
    assert got == exp, "signature oracle mismatch"
