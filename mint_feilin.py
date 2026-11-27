"""mint_feilin.py — THE FULL BROWSERLESS MINTER (0 browsers).

Complete FeiLin protocol, reverse-engineered 2026-08-23:
  cipher    : AES-128-CBC, IV '0123456789ABCDEF', Pkcs7, keys = 16-char ASCII
  sessionKey: random 16-hex per mint (client-generated)
  deviceId  : fp32 + '-h-' + ms + '-' + uuid32hex
  DeviceData: '511#' + b64(deviceId##b64(k('saf-captcha'))#b64(k('W.10054'))##b64(k(ms))) + '-504'
  Log2/3    : b64(K_a549(fp32#W#b64(k(deviceId))#W20220202#CLOUD#<ctr>#501#b64(tail)))
  token     : SG_WEB#deviceId#b64(k(minFp))#ctr#md5(pre4#daye,raolewoba!)
Flow (curl_cffi chrome TLS):
  Init(DeviceData) -> CertifyId ; Log2 -> Log3 ; UploadLog ; Verify(token+tableC) -> T001
"""
import base64
import hashlib
import hmac
import json
import random
import re
import time
import uuid
import zlib
from datetime import datetime, timezone
from urllib.parse import quote

from curl_cffi import requests as creq
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

# ---------------- constants (all static per feilin144 build, verified live) ----------
FP32 = "3795d28242a11619bc25f786f84e53d4"        # this machine's registered fp
IV = b"0123456789ABCDEF"
K_LOG23 = "a549a55c60a39aa0"                     # Log2/Log3 outer payload
K_DC = "87f879f135f27da7"                        # DeviceConfig (server session issuer)
K_ACCESS_SEC = "FqJB6iRNVYdEGpwb"                # key custodian / PREID
PREID_SALT = "daye,raolewoba!"
CAP_KEY_ID = "111jdk439dJJIjd023823201"
CAP_SECRET = "222aiJodos2938JDdosko2djd82sf0"
CLOUD_ID = "DuaneAprqkYsF3nt1yjK29Bf"
CLOUD_SECRET = "DuanemHmyeE6LXCC46sJEDUw5DTlSZ"
INIT_URL = "https://no8xfe.captcha-open-southeast.aliyuncs.com/"
VERIFY_URL = "https://no8xfe-verify.captcha-open-southeast.aliyuncs.com/"
UPLOAD_URL = "https://upload.captcha-open-southeast.aliyuncs.com/"
CLOUD_URL = "https://cloudauth-device-dualstack.ap-southeast-1.aliyuncs.com/"
SCENE = "didk33e0"

DEVICEDATA = None  # filled from template run if desired; fresh-built by default


def aes_b64(key: str, plaintext: str) -> str:
    c = AES.new(key.encode(), AES.MODE_CBC, IV)
    return base64.b64encode(c.encrypt(pad(plaintext.encode(), 16))).decode()


def aes_dec(key: str, ct_b64: str) -> str:
    from Crypto.Util.Padding import unpad
    c = AES.new(key.encode(), AES.MODE_CBC, IV)
    return unpad(c.decrypt(base64.b64decode(ct_b64)), 16).decode()


def md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def pe(s: str) -> str:
    return quote(str(s), safe="-_.~")


def rpc_sign(params: dict, secret: str) -> str:
    canon = "&".join(f"{pe(k)}={pe(v)}" for k, v in sorted(params.items()) if k != "Signature")
    sts = "POST&" + pe("/") + "&" + pe(canon)
    sig = hmac.new((secret + "&").encode(), sts.encode(), hashlib.sha1).digest()
    return base64.b64encode(sig).decode()


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_egress_ip(s) -> str:
    try:
        return s.get("https://api.ipify.org", timeout=8).text.strip()
    except Exception:
        return "103.54.108.131"


class FeilinSession:
    """One browserless FeiLin device session -> one full SG_WEB token."""

    def __init__(self, ip: str = "103.54.108.131"):
        self.sess_key = "%016x" % random.getrandbits(64)
        self.now_ms = int(time.time() * 1000)
        self.dev_uuid = uuid.uuid4().hex
        self.device_id = f"{FP32}-h-{self.now_ms}-{self.dev_uuid}"
        alpha = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        def rq(n):
            return "".join(random.choice(alpha) for _ in range(n))
        self.dyn = {
            21: base64.b64encode(bytes(random.getrandbits(8) for _ in range(8))).decode(),
            71: rq(40),
            73: rq(42),
            77: rq(10),
        }
        self.min_fp = self._freshen(open("feilin_node/tpl_minfp.txt", encoding="utf-8").read(), ip)
        self.big_fp = self._freshen(open("feilin_node/tpl_bigfp.txt", encoding="utf-8").read(), ip)

    def _freshen(self, tpl: str, ip: str) -> str:
        s = tpl
        s = re.sub(r"\b103\.54\.108\.\d{1,3}\b", ip, s)
        f = s.split("#")
        for idx, val in self.dyn.items():
            if len(f) > idx and f[idx] != "":
                f[idx] = val
        s = "#".join(f)
        ms = int(time.time() * 1000)
        def sub_ms(m):
            return str(ms - random.randint(0, 9000))
        s = re.sub(r"\b17\d{11}\b", sub_ms, s)
        return s

    def adopt_server_session(self, device_config: str):
        """Init response DeviceConfig -> server-issued sessionKey + deviceId.
        Anchors minFp timestamps to the server deviceId clock (field87 = ts+1)."""
        plain = aes_dec(K_DC, device_config)
        f = plain.split("#")
        self.sess_key = base64.b64decode(f[0]).decode()
        self.device_id = f[2]
        print("[session] server-issued key:", self.sess_key, "deviceId:", self.device_id[:40])
        ts = int(self.device_id.split("-h-")[1].split("-")[0])
        fp = self.min_fp.split("#")
        if len(fp) > 87:
            fp[87] = str(ts + 1)
            fp[72] = str(ts + random.randint(400, 700))
            fp[74] = str(ts + random.randint(1500, 2200))
            self.min_fp = "#".join(fp)
        # bigFp must carry IDENTICAL shared fields (nonces + timestamps) as minFp,
        # so the server's Log2-registered fingerprint matches the token blob.
        bf = self.big_fp.split("#")
        if len(bf) > 87 and len(fp) > 87:
            for idx in (21, 71, 72, 73, 74, 87):
                bf[idx] = fp[idx]
            self.big_fp = "#".join(bf)

    def k(self, plaintext: str) -> str:  # session-key encrypt
        return aes_b64(self.sess_key, plaintext)

    def device_data(self) -> str:
        """Init DeviceData — fully static per scene (verified byte-identical across sessions)."""
        app_meta = "W.10001.c#saf-captcha#" + SCENE + "#captcha-normal#no8xfe#sgp"
        field3 = aes_b64("c175a358550d02e2", app_meta)
        return aes_b64("45f8ac1e1de14397", "#".join([FP32, "W", field3, "W20220202", "CLOUD#"]))

    def log2_payload(self, counter: int) -> str:
        tail = "#".join([
            self.device_id,
            self.k(self.big_fp),
            self.k("saf-captcha"),
            self.k("W.10054"),
            "",
            self.k(str(int(time.time() * 1000))),
        ])
        tail_b64 = base64.b64encode(tail.encode()).decode()
        field2 = self.k("W.10054#saf-captcha#" + SCENE)
        plain = "#".join([FP32, "W", field2, "W20220202", "CLOUD",
                          str(counter), "501", tail_b64])
        return aes_b64(K_LOG23, plain)

    def log3_payload(self, counter: int) -> str:
        ms = str(int(time.time() * 1000))
        flags = "0#0#1#0#0#0#0#0#0#0#0#0#0#0#0#0#0#0#0#0#1#1#11111110111111111111111111"
        a = "#".join([self.device_id, self.k(flags), self.k("saf-captcha"),
                     self.k("W.10054"), "", self.k(ms)])
        b = "#".join([self.device_id, self.k(self.min_fp), self.k("saf-captcha"),
                     self.k("W.10054"), "", self.k(ms)])
        tail = ("511#" + base64.b64encode(a.encode()).decode() + "-504#"
                + base64.b64encode(b.encode()).decode())
        tail_b64 = base64.b64encode(tail.encode()).decode()
        field2 = self.k("W.10054#saf-captcha#" + SCENE)
        plain = "#".join([FP32, "W", field2, "W20220202", "CLOUD", str(counter), tail_b64])
        return aes_b64(K_LOG23, plain)

    def token(self, counter: int = 0) -> str:
        blob = self.k(self.min_fp)
        pre4 = "#".join(["SG_WEB", self.device_id, blob, str(counter)])
        return pre4 + "#" + md5(pre4 + "#" + PREID_SALT)


def captcha_post(s: creq.Session, url: str, action: str, extra: dict, key_id: str, secret: str) -> dict:
    params = {
        "AaduaneId": key_id, "Version": "2023-03-05", "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0", "Format": "JSON", "Timestamp": iso_now(),
        "Action": action, "SignatureNonce": str(uuid.uuid4()),
    }
    params.update(extra)
    params["Signature"] = rpc_sign(params, secret)
    hdrs = browser_hdrs()
    r = s.post(url, data=params, headers=hdrs, timeout=20)
    return r.json()


def browser_hdrs() -> dict:
    """Byte-mirrors the real SDK's request headers (captured live)."""
    return {
        "accept": "*/*",
        "accept-language": "en-US",
        "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
        "origin": "https://chat.z.ai",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36",
        "sec-ch-ua": "\"Chromium\";v=\"151\", \"Not=A?Brand\";v=\"99\"",
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": "\"Windows\"",
    }


def cloud_post(s: creq.Session, action: str, data_b64: str) -> dict:
    params = {
        "AaduaneId": CLOUD_ID, "Version": "2020-10-15", "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0", "Format": "JSON", "Action": action,
        "SignatureNonce": str(uuid.uuid4()), "Data": data_b64,
    }
    params["Signature"] = rpc_sign(params, CLOUD_SECRET)
    r = s.post(CLOUD_URL, data=params, headers=browser_hdrs(), timeout=20)
    try:
        return r.json()
    except Exception:
        return {"_raw": r.text[:300], "_status": r.status_code}


def build_table_c() -> str:
    """Tracklist cipher (from the original forge)."""
    tbl = json.load(open("cipher_table_compact.json", encoding="utf-8"))
    alpha, rows = tbl["alpha"], tbl["rows"]
    ts = int(time.time() * 1000)
    for _ in range(50):
        e = ("%032x" % random.getrandbits(128)) + json.dumps({
            "TrackList": {"mc": "", "tc": "", "mu": "", "te": "", "mp": "", "tmv": "", "ks": "", "fi": "", "startTime": ts},
            "TrackStartTime": ts, "VerifyTime": int(time.time() * 1000) + random.randint(2000, 4000),
            "arg": "LWRuLzMlK0AAIA==",
        }, separators=(",", ":"))
        p = base64.b64encode(zlib.compress(e.encode())).decode()
        if len(p) <= len(rows):
            return base64.b64encode(bytes(rows[i][alpha.index(c)] for i, c in enumerate(p))).decode()
    raise RuntimeError("P length overflow")


def mint() -> str:
    s = creq.Session(impersonate="chrome")
    ip = get_egress_ip(s)
    print("[ip]", ip)
    fs = FeilinSession(ip)

    # canonical flow (from live4 ground truth):
    # Log1 -> Init -> UploadLog -> Log2(counter=0) -> Log3 -> Log2(counter=X) -> Verify(token counter=X)
    l1 = cloud_post(s, "Log1", fs.device_data())
    print("[log1]", "registered" if "DeviceConfig" in json.dumps(l1) else l1)
    time.sleep(1.0)

    init = captcha_post(s, INIT_URL, "InitCaptchaV3",
                        {"SceneId": SCENE, "Language": "en", "Mode": "popup",
                         "DeviceData": fs.device_data()}, CAP_KEY_ID, CAP_SECRET)
    cid = init.get("CertifyId")
    print("[init]", init.get("Success"), "cId:", cid)
    if not cid:
        raise RuntimeError(f"Init failed: {init}")
    fs.adopt_server_session(init["DeviceConfig"])

    time.sleep(0.8)
    up = captcha_post(s, UPLOAD_URL, "UploadLog", {
        "log": json.dumps({
            "sId": SCENE, "pfx": "no8xfe",
            "mInit": {"t": int(time.time() * 1000) - 300, "s": True, "msg": "INIT_SUCCESS", "rt": 240},
            "hst": "captcha-open-southeast.aliyuncs.com", "cId": cid,
            "ip": ip,
            "js": {"t": int(time.time() * 1000) - 200, "s": True, "msg": "DYNAMICJS_LOADED", "rt": 830},
            "rt": 1150,
        }, separators=(",", ":")),
    }, CAP_KEY_ID, CAP_SECRET)
    print("[upload]", up.get("Success"))

    time.sleep(2.0)
    l2a = cloud_post(s, "Log2", fs.log2_payload(0))
    print("[log2#1 counter=0]", json.dumps(l2a)[:120])
    time.sleep(1.5)
    l3 = cloud_post(s, "Log3", fs.log3_payload(""))
    print("[log3]", json.dumps(l3)[:120])
    time.sleep(1.5)

    counter = random.randint(500, 3500)
    l2b = cloud_post(s, "Log2", fs.log2_payload(counter))
    print(f"[log2#2 counter={counter}]", json.dumps(l2b)[:120])
    time.sleep(2.0)

    tok = fs.token(counter=counter)
    print("[token] len", len(tok), "counter:", counter)

    # register the token the way the SDK does (Init with DeviceToken), then
    # verify against the NEW certifyId — the bisect proved the lifecycle:
    # token -> Init(DeviceToken) -> Verify(new cId)
    tok_b64 = base64.b64encode(tok.encode()).decode()
    init2 = captcha_post(s, INIT_URL, "InitCaptchaV3",
                         {"SceneId": SCENE, "DeviceToken": tok_b64}, CAP_KEY_ID, CAP_SECRET)
    print("[init2/DeviceToken]", json.dumps(init2)[:160])
    if init2.get("CertifyId"):
        cid = init2["CertifyId"]
        time.sleep(1.0)

    cvp = json.dumps({"sceneId": SCENE, "certifyId": cid, "deviceToken":
                      base64.b64encode(tok.encode()).decode(),
                      "data": build_table_c()}, separators=(",", ":"))
    ver = captcha_post(s, VERIFY_URL, "VerifyCaptchaV3",
                       {"SceneId": SCENE, "CertifyId": cid, "CaptchaVerifyParam": cvp},
                       CAP_KEY_ID, CAP_SECRET)
    print("[verify]", json.dumps(ver)[:300])
    res = ver.get("Result", {})
    if res.get("VerifyCode") == "T001":
        value = base64.b64encode(json.dumps({
            "certifyId": cid, "sceneId": SCENE, "isSign": True,
            "securityToken": res["securityToken"],
        }, separators=(",", ":")).encode()).decode()
        print("MINTED:", value[:60], "len", len(value))
        return value
    raise RuntimeError(f"verify failed: {ver}")


if __name__ == "__main__":
    mint()
