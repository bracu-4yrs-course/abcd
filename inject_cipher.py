"""Script-interception: modify the pe-chunk before it loads, injecting a
capture point at the cipher entry.

Chunk structure at the site (var names rotate per build):
    function tt(t){var n=tz(t);return function(t){
        for(var n,e,r=0,i=t.length,a="";r<i;) ... a+=fromCharCode...
        return window.btoa(a)          <-- INJECTION POINT (prefix only!)
    }((0,NS.deflate)(n))}

We replace ONLY `window.btoa(A)` with an argument-less IIFE that captures and
returns the same b64. The original inner fn + its call stay byte-identical.
Captured:
  - b64 output P (AES input) + `a` (the raw string being encoded)
  - caller chain source + runtime args (inner fn -> tt -> VM interpreter)
  - in-scope vars incl. common key names, hex-dumped if byte-like
"""
import asyncio
import base64
import json
import os
import random
import re
import time

from playwright.async_api import async_playwright

# MODE: full = inject capture wrapper | noop = append harmless comment | passthru = re-fulfill unmodified
MODE = os.environ.get("MODE", "full")

MINT_JS = """
() => new Promise((resolve) => {
    const done = (v) => resolve(v);
    (async () => {
        if (!window.initAliyunCaptcha) {
            await new Promise((res, rej) => {
                const s = document.createElement('script');
                s.src = 'https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js';
                s.onload = res; s.onerror = () => rej(new Error('sdk load'));
                document.head.appendChild(s);
            }).catch(e => done('FAIL:' + e.message));
            if (!window.initAliyunCaptcha) return;
            await new Promise(r => setTimeout(r, 1000));
        }
        if (!document.getElementById('glm-c-el')) {
            const d = document.createElement('div'); d.id = 'glm-c-el';
            d.style.cssText = 'position:absolute;left:-99999px';
            document.body.appendChild(d);
        }
        if (!document.getElementById('glm-c-btn')) {
            const b = document.createElement('button'); b.id = 'glm-c-btn'; b.type = 'button';
            b.style.cssText = 'position:absolute;left:-99999px;width:1px;opacity:0';
            document.body.appendChild(b);
        }
        window.AliyunCaptchaConfig = { region: 'sgp', prefix: 'no8xfe' };
        try {
            window.initAliyunCaptcha({
                SceneId: 'didk33e0', mode: 'popup',
                element: '#glm-c-el', button: '#glm-c-btn',
                language: 'en', timeout: 10000, delayBeforeSuccess: false,
                success: (p) => done('OK:' + p.length),
                fail: (e) => done('FAIL:' + (typeof e === 'string' ? e : JSON.stringify(e || ''))),
                onError: () => {},
                getInstance: () => {
                    const btn = document.getElementById('glm-c-btn');
                    if (btn) btn.click();
                },
            });
        } catch (e) { done('FAIL:' + (e && e.message)); }
        setTimeout(() => done('FAIL:timeout-30s'), 30000);
    })();
});
"""

JS_WRAPPER = """(function(){
  try {
    if (!window.__cc) window.__cc = [];
    const _out = window.btoa(AVAR);
    const hex = (v, c) => Array.from(v.slice(0, c)).map(x => (x & 255).toString(16).padStart(2, '0')).join('');
    const snap = (v) => (v && v.length !== undefined && typeof v !== 'string')
      ? {len: v.length, hex: hex(v, 48)}
      : (typeof v === 'object' && v !== null
        ? (() => { try { return JSON.stringify(v).slice(0, 500); } catch (e) { return String(v); } })()
        : (typeof v === 'number' || typeof v === 'boolean' ? v : String(v).slice(0, 300)));
    const ent = {t: performance.now(), outLen: _out.length, outHead: _out.slice(0, 64)};
    // in-scope vars: cipher locals + common AES key names
    ent.scope = {};
    for (const k of ['AVAR', 'key', 'iv', '_key', '_iv',
                     'b','c','d','e','f','g','h','i','j','k','l','m','n','o','p','q','r','s','t','u','v','w','x','y','z',
                     'B','C','D','E','F','G','I','J','K','L','M','N','O','P','Q','R','S','T','U','V','W','X','Y','Z','_','tt']) {
      try { const v = eval(k); if (v !== undefined) ent.scope[k] = snap(v); } catch (e) {}
    }
    // caller chain via stack (strict mode bans .callee/.caller)
    try { ent.stack = String(new Error().stack).slice(0, 2000); } catch (e) {}
    window.__cc.push(ent);
    return _out;
  } catch (e) { try { window.__cc = window.__cc || []; window.__cc.push({err: String(e)}); } catch (e2) {} return window.btoa(AVAR); }
})()"""


async def main() -> None:
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(headless=False)
    ctx = await browser.new_context(locale="en-US")

    async def patch_pe_chunk(route):
        resp = await route.fetch()
        body = await resp.text()
        url = route.request.url

        m = re.search(r"window\.btoa\((\w+)\)\}\(\(0,(\w+)\.deflate\)\((\w+)\)\)", body)
        with open("pe_original.js", "w", encoding="utf-8") as f:  # always save for offline analysis
            f.write(body)
        all_m = re.findall(r"window\.btoa\(\w+\)\}\(\(0,\w+\.deflate\)\(\w+\)\)", body)
        print("  occurrence count: %d" % len(all_m))

        # VM opcode arithmetic trace: find XOR-shaped handler (opcode number rotates per build)
        xor_m = re.search(r"(\d+)==(\w+)\?\((\w+)=(\w+)\.pop\(\),(\w+)=~\(~\((\w+)=\4\.pop\(\)\)\|~\3\)", body)
        if xor_m and MODE == "full":
            A_v, f_v, l_v = xor_m.group(2), xor_m.group(3), xor_m.group(6)
            tail_re = re.compile(r"\((\w+)=(\w+)\[(\w+)\+\+\]\)&&(\w+)\.push\((\w+)\)")
            rec = (",(window.__vm2&&!window.__vm2done)&&(window.__vm2.push([%s,%s,%s,%s]),"
                   "window.__vm2.length>120000&&(window.__vm2done=!0))" % (A_v, f_v, l_v, "\\5"))
            def tail_wrap(mm):
                return mm.group(0) + rec.replace("\\5", mm.group(5))
            body, n_tail = tail_re.subn(tail_wrap, body)
            print("  VM arith tails instrumented: %d (A=%s f=%s l=%s)" % (n_tail, A_v, f_v, l_v))
        elif MODE == "full":
            print("  VM xor handler NOT FOUND")
        vm_pat = re.compile(r"(\w+)=null===(\w+)\?(\w+)\.apply\((\w+),(\w+)\):\2\[(\w+)\]\.apply\(\2,\5\)")
        vm_m = vm_pat.search(body)
        if vm_m and MODE == "full":
            p_v, h_v, l_v, u_v, o_v, l2_v = vm_m.groups()
            target = vm_m.group(0)
            wrap = (
                "{p}=function(){{try{{var __r=null==={h}?{l}.apply({u},{o}):{h}[{l2}].apply({h},{o});"
                "if(window.__vm){{"
                "try{{var __a=Array.prototype.slice.call({o});"
                "if(__a.length===2&&typeof __a[0]==='string'&&__a[0].length>100&&__a[0].charCodeAt(0)===101"
                "&&typeof __a[1]==='string'&&__a[1].length===16&&!window.__cipherFn){{"
                "window.__cipherFn=(null==={h}?{l}:{h}[{l2}]);window.__cipherArgs=__a;}}}}catch(__e2){{}}"
                "var __d={{m:(null==={h}?String({l}):String({l2})).slice(0,30),"
                "a:Array.prototype.slice.call({o}).map(function(x){{return typeof x==='number'?x:"
                "(x&&x.length!==undefined&&typeof x!=='string'?{{n:x.length,h:Array.from(x.slice(0,8)).map(function(q){{return (q&255).toString(16)}}).join('')}}:"
                "String(x).slice(0,20))}}).slice(0,8),"
                "r:(__r&&__r.length!==undefined&&typeof __r!=='string')?{{n:__r.length}}:"
                "(typeof __r==='number'?__r:String(__r).slice(0,20))}};"
                "window.__vm.push(__d);if(window.__vm.length>40000)window.__vm.shift();}}"
                "return __r}}catch(__e){{return null==={h}?{l}.apply({u},{o}):{h}[{l2}].apply({h},{o})}}}}()".format(
                    p=p_v, h=h_v, l=l_v, u=u_v, o=o_v, l2=l2_v)
            )
            body = body.replace(target, wrap, 1)
            print("  VM apply-dispatch hooked")
        elif MODE == "full":
            print("  VM pattern NOT FOUND")
        # closure factory hook: capture the cipher fn (called as plain JS, not via apply)
        clo_m = re.search(r"(\w+)=function\((\w+)\)\{return function\(\)\{return (\w+)\(\2,(\w+),(\w+),(\w+),\{s:(\w+),t:this,r:1\},arguments\)\}\}\((\w+)\)", body)
        if clo_m and MODE == "full":
            p_v, n_v, t_v, e_v, r_v, i_v, s_v, l_v = clo_m.groups()
            orig = clo_m.group(0)
            repl = (
                "{p}=function({n}){{return function __ccap(){{try{{if(!window.__cipherFn&&arguments.length===2"
                "&&typeof arguments[0]==='string'&&arguments[0].length>100&&arguments[0].charCodeAt(0)===101"
                "&&typeof arguments[1]==='string'&&arguments[1].length===16){{"
                "window.__cipherFn=__ccap;window.__cipherArgs=[arguments[0],arguments[1]];}}}}catch(e){{}}"
                "return {t}({n},{e},{r},{i},{{s:{s},t:this,r:1}},arguments)}}}}({l})".format(
                    p=p_v, n=n_v, t=t_v, e=e_v, r=r_v, i=i_v, s=s_v, l=l_v)
            )
            body = body.replace(orig, repl, 1)
            print("  VM closure factory hooked")
        # VM prologue hook: the cipher is the ENTRY call (args [P,key] via t's o param)
        pro_m = re.search(r"for\(\((\w+)=Object\.create\((\w+)\.s\|\|\{\}\)\)\._=window", body)
        if pro_m and MODE == "full":
            ps_v, pa_v = pro_m.group(1), pro_m.group(2)
            # find enclosing dispatcher signature: function T(n,e,r,i,a,o){var ...;
            back = body[max(0, pro_m.start() - 500):pro_m.start()]
            sig = re.search(r"(\w+)\((\w+),(\w+),(\w+),(\w+),(\w+),(\w+)\)\{var \w+(,\w+)*;", back)
            if sig:
                t_v, n_v, e_v, r_v, i_v, a2_v, o_v = sig.group(1), sig.group(2), sig.group(3), sig.group(4), sig.group(5), sig.group(6), sig.group(7)
                orig_pro = pro_m.group(0)
                repl_pro = (
                    "for((%s=Object.create(%s.s||{}))._=window,"
                    "(!window.__cipherFn&&%s&&%s.length===2&&typeof %s[0]==='string'&&%s[0].length>100"
                    "&&%s[0].charCodeAt(0)===101&&typeof %s[1]==='string'&&%s[1].length===16&&"
                    "(window.__cipherFn=function(nn,ee,rr,ii,ss,tt){return function(){"
                    "return tt(nn,ee,rr,ii,{s:ss,t:this,r:1},arguments)}}(%s,%s,%s,%s,%s,%s),"
                    "window.__cipherArgs=[%s[0],%s[1]]))" % (
                        ps_v, pa_v, o_v, o_v, o_v, o_v, o_v, o_v, o_v,
                        n_v, e_v, r_v, i_v, ps_v, t_v, o_v, o_v)
                )
                body = body.replace(orig_pro, repl_pro, 1)
                print("  VM prologue hooked (t=%s o=%s)" % (t_v, o_v))
            else:
                print("  VM prologue sig NOT FOUND")
        # two passes: collect (NAME,var) pairs, then make each getter snapshot ALL of them
        pairs = re.findall(r"(\w+):function\(\)\{return (\w+)\}", body)
        snap_code = ("try{var K=window.__k=window.__k||{};" +
                     "".join("K['%s']=%s;" % (n2, v2) for n2, v2 in pairs) + "}catch(e){}")

        def const_wrap(mm):
            name, var = mm.group(1), mm.group(2)
            return "%s:function(){%sreturn %s}" % (name, snap_code, var)
        body2, n_const = re.subn(r"(\w+):function\(\)\{return (\w+)\}", const_wrap, body, count=0)
        if n_const:
            body = body2
            print("  const getters wrapped: %d (pairs: %s)" % (n_const, [p[0] for p in pairs][:14]))

        if MODE == "noop":
            body = body + "\n/*probe-noop*/"
            print("  NOOP comment appended")
        elif MODE == "passthru":
            print("  passthrough (unmodified re-fulfill)")
        elif m:
            a_var, ns_var, n_var = m.group(1), m.group(2), m.group(3)
            target_full = "window.btoa(%s)}((0,%s.deflate)(%s))" % (a_var, ns_var, n_var)
            prefix = "window.btoa(%s)" % a_var
            injected = JS_WRAPPER.replace("AVAR", a_var)
            # replace ONLY within the full-pattern site: keep original call structure byte-identical
            body = body.replace(target_full, injected + target_full[len(prefix):], 1)
            print("  matched a=%s ns=%s n=%s -> INJECTED into %s" % (a_var, ns_var, n_var, url.split("/")[-1]))
        else:
            print("  target NOT FOUND in %s (len %d)" % (url.split("/")[-1], len(body)))

        # drop content-encoding/length: original headers say gzip/br but body is now plain text
        headers = {k: v for k, v in resp.headers.items()
                   if k.lower() not in ("content-encoding", "content-length")}
        await route.fulfill(status=resp.status, headers=headers, body=body)

    await ctx.route("**/captcha-frontend/dynamicJS/**/pe.*.js", patch_pe_chunk)

    # patch the main SDK: capture KEY_SECRET + unsigned params + signature value
    async def patch_sdk(route):
        resp = await route.fetch()
        body = await resp.text()
        n1 = n2 = n3 = 0
        body, n1 = re.subn(r"(\w+)\.KEY_SECRET", r"(window.__KS=\1.KEY_SECRET,\1.KEY_SECRET)", body, count=1)
        body, n2 = re.subn(r"(\w+)\.SignatureNonce=(\w+)\(\)",
                           r"\1.SignatureNonce=\2(),(window.__sigp=window.__sigp||[]).push(JSON.parse(JSON.stringify(\1)))", body, count=1)
        body, n3 = re.subn(r"\.Signature=(\w+)", r".Signature=(window.__sigv=\1,\1)", body, count=1)
        print("  SDK patched: KEY_SECRET:%d nonce:%d sig:%d" % (n1, n2, n3))
        headers = {k: v for k, v in resp.headers.items()
                   if k.lower() not in ("content-encoding", "content-length")}
        await route.fulfill(status=resp.status, headers=headers, body=body)

    await ctx.route("**/aliyunCaptcha/AliyunCaptcha.js", patch_sdk)

    # FRESH-PAIR MODE: abort the browser's own Verify request (token stays unused)
    fresh = {}

    async def abort_verify(route):
        try:
            pd = route.request.post_data or ""
            if "VerifyCaptchaV3" in pd:
                fresh["verify_body"] = pd[:20000]
                await route.abort()
                return
        except Exception:
            pass
        await route.continue_()

    if os.environ.get("FRESHPAIR") == "1":
        await ctx.route("**/*.aliyuncs.com/**", abort_verify)

    page = await ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)[:200]))

    # global btoa hook: landmarks + marks; gate __vm2 arith trace to cipher window
    await page.add_init_script("""
    (function () {
      window.__vm = [];
      window.__vm2 = null;        // arith trace: null until P landmark
      window.__vm2done = false;
      // FORGEDATA: swap verify data + resign via WebCrypto HMAC-SHA1
      window.__KS2 = '222aiJodos2938JDdosko2djd82sf0';
      const osend = XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.send = function (body) {
        try {
          if (typeof body === 'string' && body.indexOf('VerifyCaptchaV3') !== -1 && window.__myC) {
            const self = this;
            const params = {};
            body.split('&').forEach(kv => {
              const i = kv.indexOf('=');
              if (i > 0) params[decodeURIComponent(kv.slice(0, i))] = decodeURIComponent(kv.slice(i + 1));
            });
            const cvp = JSON.parse(params.CaptchaVerifyParam);
            cvp.data = window.__myC;
            params.CaptchaVerifyParam = JSON.stringify(cvp);
            delete params.Signature;
            const pe = s => encodeURIComponent(String(s)).replace(/[!'()*]/g,
              c => '%' + c.charCodeAt(0).toString(16).toUpperCase());
            const canon = Object.keys(params).map(k => pe(k) + '=' + pe(params[k])).sort().join('&');
            const sts = 'POST&' + pe('/') + '&' + pe(canon);
            crypto.subtle.importKey('raw', new TextEncoder().encode(window.__KS2 + '&'),
              {name: 'HMAC', hash: 'SHA-1'}, false, ['sign']).then(k =>
              crypto.subtle.sign('HMAC', k, new TextEncoder().encode(sts))
            ).then(sig => {
              let b = '';
              new Uint8Array(sig).forEach(x => b += String.fromCharCode(x));
              params.Signature = btoa(b);
              const nb = Object.keys(params).map(k => encodeURIComponent(k) + '=' + encodeURIComponent(params[k])).join('&');
              window.__forgedSent = (window.__forgedSent || 0) + 1;
              return osend.call(self, nb);
            }).catch(e => { window.__forgedErr = String(e); return osend.call(self, body); });
            return;
          }
        } catch (e) { window.__forgedErr = String(e); }
        return osend.call(this, body);
      };
      window.__sub = [];
      if (crypto && crypto.subtle) {
        const oi = crypto.subtle.importKey.bind(crypto.subtle);
        crypto.subtle.importKey = function (fmt, keyData, alg, ext, uses) {
          try {
            window.__sub.push({op: 'importKey', fmt: fmt, alg: JSON.stringify(alg),
              key: keyData && keyData.byteLength !== undefined
                ? Array.from(new Uint8Array(keyData)).map(x => x.toString(16).padStart(2, '0')).join('')
                : String(keyData).slice(0, 100)});
          } catch (e) {}
          return oi(fmt, keyData, alg, ext, uses);
        };
        const os = crypto.subtle.sign.bind(crypto.subtle);
        crypto.subtle.sign = function (alg, key, data) {
          try {
            window.__sub.push({op: 'sign', alg: typeof alg === 'string' ? alg : JSON.stringify(alg),
              data: data && data.byteLength !== undefined
                ? new TextDecoder().decode(new Uint8Array(data)).slice(0, 600)
                : String(data).slice(0, 200)});
          } catch (e) {}
          return os(alg, key, data);
        };
      }
      const ob = window.btoa.bind(window);
      window.__bto = [];
      window.btoa = function (s) {
        const out = ob(s);
        try {
          window.__bto.push({
            i: String(s).slice(0, 48),
            o: String(out).slice(0, 48),
            ol: out.length,
            st: String(new Error().stack).slice(0, 900),
          });
          if (window.__bto.length > 200) window.__bto.shift();
          window.__vm.push({ mark: out.slice(0, 24), ol: out.length });
          if (out.length > 150 && out.slice(0, 4) === 'eJx1' && window.__vm2 === null) {
            window.__vm2 = [];   // P produced -> cipher starts
          } else if (out.slice(0, 6) === 'JRMlgg' ) {
            window.__vm2done = true;  // C produced -> cipher done
          }
        } catch (e) {}
        return out;
      };
    })();
    """)
    wire = []

    def on_request(req):
        try:
            u = req.url
            if "aliyuncs.com" in u and req.method == "POST" and req.post_data:
                wire.append({"url": u, "body": req.post_data[:30000]})
        except Exception:
            pass

    page.on("request", on_request)
    responses = []

    async def on_response(resp):
        try:
            if "aliyuncs.com" in resp.url:
                responses.append({"url": resp.url, "body": (await resp.text())[:10000]})
        except Exception:
            pass

    page.on("response", on_response)
    await page.goto("https://chat.z.ai/", wait_until="domcontentloaded", timeout=45000)
    await asyncio.sleep(5)
    # FORGEDATA mode: pre-compute my forged C BEFORE mint (swap + resign happens in XHR hook)
    if os.environ.get("FORGEDATA") == "1":
        tc = json.load(open("cipher_table_compact.json"))
        alpha_s, rows_s = tc["alpha"], tc["rows"]
        import zlib as _zlib
        now = int(time.time() * 1000)
        E = ("%032x" % random.getrandbits(128)) + json.dumps(
            {"TrackList": {"mc": "", "tc": "", "mu": "", "te": "", "mp": "", "tmv": "", "ks": "",
                           "fi": "", "startTime": now - 2000},
             "TrackStartTime": now - 2000, "VerifyTime": now, "arg": "LWRuLzMlK0AAIA=="},
            separators=(",", ":"))
        P = base64.b64encode(_zlib.compress(E.encode())).decode()
        if len(P) > len(rows_s):
            raise SystemExit("P too long: %d" % len(P))
        C = base64.b64encode(bytes(rows_s[i][alpha_s.index(c)] for i, c in enumerate(P))).decode()
        await page.evaluate("C => { window.__myC = C; }", C)
        print("  FORGEDATA armed: C len %d head %s" % (len(C), C[:24]))

    r = await page.evaluate(MINT_JS)
    capture = await page.evaluate("() => window.__cc || []")
    consts = await page.evaluate("""() => {
        const o = {};
        for (const [k, v] of Object.entries(window.__k || {})) {
            if (typeof v === 'string') o[k] = v.length > 300 ? v.slice(0, 300) : v;
            else if (v && v.length !== undefined) o[k] = {len: v.length, hex: Array.from(v.slice(0, 48)).map(x => (x & 255).toString(16).padStart(2, '0')).join('')};
            else if (typeof v === 'number' || typeof v === 'boolean') o[k] = v;
            else if (v && typeof v === 'object') { try { o[k] = JSON.stringify(v).slice(0, 400); } catch (e) { o[k] = String(v); } }
        }
        return o;
    }""")
    print("consts:", json.dumps({k: (v[:60] if isinstance(v, str) else v) for k, v in consts.items()})[:600])
    print("mint: %s | captures: %d | pageerrors: %s" % (r[:40] if isinstance(r, str) else r, len(capture), errors[:3]))
    if os.environ.get("FORGEDATA") == "1":
        swapinfo = await page.evaluate("() => ({sent: window.__forgedSent || 0, err: window.__forgedErr || null})")
        print("  FORGEDATA swap:", json.dumps(swapinfo))

    bto = await page.evaluate("() => window.__bto || []")
    vm = await page.evaluate("() => (window.__vm || []).slice(-25000)")
    vm2 = await page.evaluate("() => window.__vm2 || []")
    sub = await page.evaluate("() => window.__sub || []")
    print("btoa calls: %d | vm ops: %d | vm2 arith: %d | subtle ops: %d" % (len(bto), len(vm), len(vm2), len(sub)))

    # ORACLE: re-invoke the captured cipher fn with chosen inputs
    oracle = await page.evaluate("""
    () => {
      const fn = window.__cipherFn;
      if (!fn) return {have: false};
      const [P0, K0] = window.__cipherArgs;
      const out = {};
      out.have = true;
      out.origLen = P0.length;
      out.keyLen = K0.length;
      try { out.r1 = fn(P0, K0); out.r1len = out.r1 ? out.r1.length : null; } catch (e) { out.r1err = String(e); }
      // determinism + same key
      try { out.r2 = fn(P0, K0); out.same = out.r1 === out.r2; } catch (e) { out.r2err = String(e); }
      // single char change at pos 0 and pos 100 (diffusion)
      try {
        const Pa = P0.slice(0, 100) + (P0[100] === 'A' ? 'B' : 'A') + P0.slice(101);
        out.ra = fn(Pa, K0);
        if (out.r1 && out.ra) {
          const d = [];
          for (let i = 0; i < out.r1.length; i++) if (out.r1[i] !== out.ra[i]) d.push(i);
          out.diff100 = d.slice(0, 30);
          out.diff100n = d.length;
        }
      } catch (e) { out.raerr = String(e); }
      // different key
      try {
        const Kb = K0.split('').map(c => c === 'a' ? 'b' : 'a').join('');
        out.rb = fn(P0, Kb);
        out.keySens = out.rb && out.r1 ? out.rb.slice(0, 8) !== out.r1.slice(0, 8) : null;
      } catch (e) { out.rberr = String(e); }
      // short input
      try { out.rs = fn('AAAAAAAAAAAAAAAA', K0); out.rsOut = out.rs ? out.rs.slice(0, 24) : null; out.rsLen = out.rs ? out.rs.length : null; } catch (e) { out.rserr = String(e); }
      // constant input (structure visibility)
      try { out.rc = fn('A'.repeat(64), K0); out.rcOut = out.rc ? out.rc.slice(0, 48) : null; } catch (e) { out.rcerr = String(e); }
      // FULL TABLE SWEEP: positions [START,TARGET) with padded base (pos-independence proven)
      try {
        window.__vm = null; window.__vm2 = null; window.__vm2done = true;  // disable tracing: speed
        const ALPHA = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=';
        const TARGET = 308, START = 180;
        const base = (P0 + 'A'.repeat(TARGET)).slice(0, TARGET);
        const tbl = [];
        for (let i = START; i < TARGET; i++) {
          const row = {};
          for (const ch of ALPHA) {
            const P2 = base.slice(0, i) + ch + base.slice(i + 1);
            const r = fn(P2, K0);
            row[ch] = r ? atob(r).charCodeAt(i) : null;
          }
          tbl.push(row);
        }
        out.tbl = tbl;
        out.tblStart = START;
        out.tblLen = tbl.length;
        // verify overlap region vs real P0 ciphertext
        const rawP0 = atob(out.r1);
        let ok = true;
        for (let i = START; i < P0.length; i++) {
          if (tbl[i - START][P0[i]] !== rawP0.charCodeAt(i)) { ok = false; out.badI = i; break; }
        }
        out.tblVerify = ok;
      } catch (e) { out.tblErr = String(e); }
      return out;
    }
    """)
    print("oracle:", json.dumps({k: (v[:60] if isinstance(v, str) else v) for k, v in oracle.items()})[:700])
    ks = await page.evaluate("() => ({ks: window.__KS || null, sigv: window.__sigv || null, np: (window.__sigp||[]).length})")
    print("SDK capture:", json.dumps({k: (str(v)[:60] if v else v) for k, v in ks.items()}))
    with open("cipher_scope.json", "w", encoding="utf-8") as f:
        json.dump({"mint": r, "pageerrors": errors, "captures": capture, "consts": consts,
                   "wire": wire, "responses": responses, "btoa": bto, "vm": vm, "vm2": vm2,
                   "oracle": oracle, "subtle": sub, "sdk": ks, "fresh": fresh}, f, indent=1)
    print("saved -> cipher_scope.json")

    for i, c in enumerate(capture[:3]):
        print("== capture %d: outLen=%s scopeKeys=%s stack?%s" % (
            i, c.get("outLen"), list((c.get("scope") or {}).keys())[:14], bool(c.get("stack"))))

    await browser.close()


asyncio.run(main())
