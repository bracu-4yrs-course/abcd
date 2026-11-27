# Probe chat.z.ai's live /api/models lineup: direct + via Railway tor relay.
import json
import sys
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/143.0.0.0 Mobile Safari/537.36")
RELAY = "https://tor-relay-production.up.railway.app"
RKEY = "abababab.1"


def fetch(url, headers=None, timeout=40):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read().decode("utf-8", "replace"), r.headers.get("content-type", "")


def via_relay(target, headers=None):
    url = RELAY + "/proxy?url=" + urllib.parse.quote(target, safe="")
    h = {"X-Proxy-Key": RKEY, "User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    return fetch(url, h)


def mint_token(via):
    try:
        if via == "direct":
            st, body, ct = fetch("https://chat.z.ai/api/v1/auths/", {"User-Agent": UA, "Accept": "application/json"})
        else:
            st, body, ct = via_relay("https://chat.z.ai/api/v1/auths/")
        j = json.loads(body)
        tok = j.get("token")
        print("guest mint [%s]: HTTP %s token=%s..." % (via, st, (tok or "")[:18]))
        return tok
    except Exception as e:
        print("guest mint [%s] FAILED: %s" % (via, e))
        return None


def list_models(tok, via):
    hdr = {"Authorization": "Bearer " + tok, "Accept": "application/json", "User-Agent": UA}
    try:
        if via == "direct":
            st, body, ct = fetch("https://chat.z.ai/api/models", hdr)
        else:
            st, body, ct = via_relay("https://chat.z.ai/api/models", hdr)
        print("models [%s]: HTTP %s ct=%s len=%d" % (via, st, ct, len(body)))
        if "<" in body[:100]:
            print("  HTML page — not JSON:", body[:120])
            return None
        j = json.loads(body)
        data = j.get("data") or []
        ids = sorted(str(m.get("id")) for m in data if m.get("id"))
        print("  %d models" % len(ids))
        for i in ids:
            print("   ", i)
        return ids
    except Exception as e:
        print("models [%s] FAILED: %s" % (via, e))
        return None


for via in ("direct", "relay"):
    tok = mint_token(via)
    if tok:
        ids = list_models(tok, via)
        if ids is not None:
            print("x-preview-l present:", any("x-preview" in i.lower() for i in ids))
            break
