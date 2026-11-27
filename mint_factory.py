"""mint_factory.py — PRODUCTION VALUE FACTORY.

One Playwright harvest (device session) -> unlimited browserless 280-char mints.

Protocol (fully reverse-engineered, 2026-08-23):
  HARVEST (once per session, browser):
    page on chat.z.ai, verify-aborted -> full SG_WEB token + sessKey + fpPlain
  MINT (per value, browserless, curl_cffi chrome TLS):
    Log1(DeviceData static) -> Init(DeviceData) -> new CertifyId
    -> Verify(token: browser deviceId + SYNTHETIC blob + random ctr + md5)
    blob = AES_sessKey(fp with fresh nonces/ts/egress-IP)
  value = b64(json{certifyId, sceneId, isSign, securityToken})  # 280 chars
"""
import asyncio
import base64
import json
import random
import re
import time

from playwright.async_api import async_playwright

src = open("inject_cipher.py", encoding="utf-8").read()
MINT_JS = re.search(r'MINT_JS = """(.*?)"""', src, re.S).group(1)

INIT_HOOK = r"""
(function () {
  window.__lastTok = null;
  window.__sessKey = null;
  window.__minFpPlain = null;
  const ob = window.btoa.bind(window);
  window.btoa = function (s) {
    const out = ob(s);
    try {
      if (out.startsWith('U0dfV0VC') && !out.startsWith('U0dfV0VCX1BSRUlE') && out.length > 1000) {
        window.__lastTok = out;
      }
    } catch (e) {}
    return out;
  };
  window.__encLog = [];
  let _crypt = undefined;
  function wrap(C) {
    try {
      const oenc = C.AES.encrypt;
      C.AES.encrypt = function (msg, key, cfg) {
        const r = oenc.apply(this, arguments);
        try {
          let plain = '';
          try { plain = typeof msg === 'string' ? msg : msg.toString(C.enc.Utf8); } catch (e) {}
          if (plain.length > 300 && plain.startsWith('W.10054')) {
            window.__encLog.push({
              plain: plain,
              key: C.enc.Utf8.stringify(key),
              out: String(r.toString()),
            });
          }
        } catch (e) {}
        return r;
      };
    } catch (e) {}
  }
  try {
    Object.defineProperty(window, '__ALIYUN_CRYPT', {
      configurable: true,
      get() { return _crypt; },
      set(v) { _crypt = v; if (v && v.AES) wrap(v); },
    });
  } catch (e) {}
})();
"""


class DeviceSession:
    """A harvested FeiLin device session (the trust anchor)."""

    def __init__(self, raw_token: str, sess_key: str, fp_plain: str):
        self.parts = raw_token.split("#")
        self.sess_key = sess_key
        self.fp = fp_plain.split("#")
        self.devts = int(self.parts[1].split("-h-")[1].split("-")[0])

    def synth_token(self, egress_ip: str, md5fn) -> str:
        from mint_feilin import aes_b64
        fp = list(self.fp)
        alpha = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        def rq(n):
            return "".join(random.choice(alpha) for _ in range(n))
        fp[87] = str(self.devts + 1)
        fp[72] = str(self.devts + random.randint(400, 700))
        fp[74] = str(self.devts + random.randint(1500, 2200))
        fp[71] = rq(40)
        fp[73] = rq(42)
        if len(fp) > 77 and fp[77]:
            fp[77] = rq(10)
        fp[21] = base64.b64encode(bytes(random.getrandbits(8) for _ in range(8))).decode()
        fp[42] = egress_ip
        blob = aes_b64(self.sess_key, "#".join(fp))
        ctr = str(random.randint(500, 3500))
        pre = "#".join([self.parts[0], self.parts[1], blob, ctr])
        return pre + "#" + md5fn(pre + "#daye,raolewoba!")


async def harvest_device_session(headless: bool = False,
                                 proxy: dict | None = None) -> DeviceSession:
    pw = None
    browser = None
    try:
        pw = await async_playwright().start()
        launch: dict = {"headless": headless}
        if proxy:
            # Playwright-native proxy: {server, username, password} — the
            # whole harvest browser rides the given circuit (e.g. an
            # isolated tor exit; each credential pair = its own exit IP).
            launch["proxy"] = proxy
        browser = await pw.chromium.launch(**launch)
        ctx = await browser.new_context(locale="en-US")

        async def pass_route(route):
            try:
                pd = route.request.post_data or ""
                if "VerifyCaptchaV3" in pd:
                    await route.abort()
                    return
            except Exception:
                pass
            try:
                await route.continue_()
            except Exception:
                pass

        await ctx.route("**/*.aliyuncs.com/**", pass_route)
        page = await ctx.new_page()
        await page.add_init_script(INIT_HOOK)
        await page.goto("https://chat.z.ai/", wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(5)
        try:
            await page.evaluate(MINT_JS)
        except Exception:
            pass
        for _ in range(45):
            tok_b64 = await page.evaluate("() => window.__lastTok || null")
            if tok_b64:
                raw = base64.b64decode(tok_b64).decode("utf-8", "replace")
                blob = raw.split("#")[2]
                entries = await page.evaluate("() => window.__encLog || []")
                chosen = None
                for e in entries:
                    if e.get("out") == blob:
                        chosen = e
                        break
                if chosen is None and entries:
                    chosen = entries[0]
                if not chosen:
                    return None
                return DeviceSession(raw, chosen.get("key"), chosen.get("plain"))
            await asyncio.sleep(1)
        return None
    finally:
        if browser is not None:
            try: await browser.close()
            except Exception: pass
        if pw is not None:
            try: await pw.stop()
            except Exception: pass


def mint_value(s, M, dev: DeviceSession, diag: dict = None) -> str:
    """One browserless mint. Returns the 280-char value or None."""
    ip = M.get_egress_ip(s)
    if diag is not None:
        diag["ip"] = ip
        diag["devts"] = dev.devts
    fs = M.FeilinSession(ip)
    M.cloud_post(s, "Log1", fs.device_data())
    time.sleep(0.4)
    init = M.captcha_post(s, M.INIT_URL, "InitCaptchaV3",
                          {"SceneId": M.SCENE, "Language": "en", "Mode": "popup",
                           "DeviceData": fs.device_data()}, M.CAP_KEY_ID, M.CAP_SECRET)
    cid = init.get("CertifyId")
    if not cid:
        return None
    tok = dev.synth_token(ip, M.md5)
    cvp = json.dumps({"sceneId": M.SCENE, "certifyId": cid,
                      "deviceToken": base64.b64encode(tok.encode()).decode(),
                      "data": M.build_table_c()}, separators=(",", ":"))
    ver = M.captcha_post(s, M.VERIFY_URL, "VerifyCaptchaV3",
                         {"SceneId": M.SCENE, "CertifyId": cid, "CaptchaVerifyParam": cvp},
                         M.CAP_KEY_ID, M.CAP_SECRET)
    res = ver.get("Result", {})
    code = res.get("VerifyCode")
    print("[verify]", code, "ip:", ip)
    if diag is not None:
        diag["code"] = code
        diag["http_status"] = ver.get("HttpStatusCode")
        diag["msg"] = json.dumps(ver)[:200]
    if code == "T001":
        return base64.b64encode(json.dumps({
            "certifyId": cid, "sceneId": M.SCENE, "isSign": True,
            "securityToken": res["securityToken"],
        }, separators=(",", ":")).encode()).decode()
    return None


class ValueFactory:
    """Keeps a device session hot and mints values on demand."""

    def __init__(self):
        from curl_cffi import requests as creq
        import mint_feilin as M
        self.M = M
        self.s = creq.Session(impersonate="chrome")
        self.dev = None

    def refresh(self):
        self.dev = asyncio.run(harvest_device_session())
        return self.dev is not None

    def mint(self) -> str:
        if self.dev is None:
            raise RuntimeError("no device session; call refresh() first")
        return mint_value(self.s, self.M, self.dev)


if __name__ == "__main__":
    import sys
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    f = ValueFactory()
    print("[factory] harvesting device session...")
    if not f.refresh():
        print("[factory] HARVEST FAILED")
        sys.exit(1)
    print("[factory] session ready, deviceId:", f.dev.parts[1][:44])
    values = []
    for i in range(count):
        v = f.mint()
        print(f"[factory] mint[{i}] -> {'OK len ' + str(len(v)) if v else 'FAIL'}")
        if v:
            values.append(v)
        time.sleep(1.0)
    json.dump({"values": values}, open("factory_values.json", "w"))
    print(f"[factory] DONE: {len(values)}/{count} values -> factory_values.json")
