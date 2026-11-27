import io
changes = []

# 1. relays.py: paused_relays support
p = 'glm2api/relays.py'
src = io.open(p, encoding='utf-8').read()
if 'paused_relays' not in src:
    old = '''        if self.enabled():
            for r in self.relays():
                out.append(Egress(f"relay:{r}", "relay", url=r))'''
    new = '''        if self.enabled():
            paused = self._paused_relays()
            for r in self.relays():
                if r.rstrip("/") not in paused:
                    out.append(Egress(f"relay:{r}", "relay", url=r))'''
    if old in src:
        src = src.replace(old, new)
        old2 = '    def aux_relays(self) -> list[str]:'
        new2 = '    def _paused_relays(self) -> set:\n        try:\n            from . import db\n            raw = db.get_setting("paused_relays", "") or ""\n            paused = set()\n            for part in raw.split(","):\n                for line in part.splitlines():\n                    line = line.strip().rstrip("/")\n                    if line:\n                        paused.add(line)\n            return paused\n        except Exception:\n            return set()\n\n    def pause_relay(self, url: str) -> None:\n        paused = self._paused_relays()\n        paused.add(url.rstrip("/"))\n        from . import db\n        db.set_setting("paused_relays", chr(10).join(sorted(paused)))\n\n    def resume_relay(self, url: str) -> None:\n        paused = self._paused_relays()\n        paused.discard(url.rstrip("/"))\n        from . import db\n        db.set_setting("paused_relays", chr(10).join(sorted(paused)))\n\n    def aux_relays(self) -> list[str]:'
        if old2 in src:
            src = src.replace(old2, new2, 1)
        changes.append('relays.py paused_relays')

io.open(p, 'w', encoding='utf-8').write(src)
import ast; ast.parse(src)

# 2. admin.py: relay pause/resume API + JS
p = 'glm2api/admin.py'
src = io.open(p, encoding='utf-8').read()
if '/admin/api/relays/pause' not in src:
    old = '@router.get("/admin/api/egress-status")'
    new = '''@router.post("/admin/api/relays/pause")
async def api_relay_pause(request: Request):
    if (g := _guard(request)): return g
    from .relays import egress_pool
    b = await request.json()
    egress_pool.pause_relay(b.get("url", ""))
    return _json({"ok": True})


@router.post("/admin/api/relays/resume")
async def api_relay_resume(request: Request):
    if (g := _guard(request)): return g
    from .relays import egress_pool
    b = await request.json()
    egress_pool.resume_relay(b.get("url", ""))
    return _json({"ok": True})


@router.get("/admin/api/egress-status")'''
    if old in src:
        src = src.replace(old, new, 1)
        changes.append('admin.py relay API')

if 'pauseRelay' not in src:
    old = 'function renderEgress(d){'
    new = 'async function pauseRelay(url){ await fetch(API+\'/relays/pause\',{method:\'POST\',headers:{\'content-type\':\'application/json\'},body:JSON.stringify({url:url})}); toast(\'Relay paused\'); loadRelays(); }\nasync function resumeRelay(url){ await fetch(API+\'/relays/resume\',{method:\'POST\',headers:{\'content-type\':\'application/json\'},body:JSON.stringify({url:url})}); toast(\'Relay resumed\'); loadRelays(); }\nfunction renderEgress(d){'
    if old in src:
        src = src.replace(old, new, 1)
        changes.append('admin.py relay JS')

io.open(p, 'w', encoding='utf-8').write(src)
ast.parse(src)

# 3. server.py: relay payment error -> egress cooldown
p = 'glm2api/server.py'
src = io.open(p, encoding='utf-8').read()
if 'deployment_disabled' not in src.lower():
    idx = src.find('except UpstreamError as e:', src.find('for egress_i, egress in enumerate(lap):'))
    if idx > 0:
        old = 'except UpstreamError as e:'
        insert = '                except UpstreamError as e:\n                    if egress.kind == "relay" and ("payment required" in str(e).lower() or "deployment_disabled" in str(e).lower()):\n                        last_err = e\n                        egress_pool.cooldown(egress.key, seconds=86400)\n                        dbg("egress", relay=egress.key, delta="payment/disabled 24h cooldown")\n                        continue\n'
        src = src[:idx] + insert + src[idx+len(old):]
        changes.append('server.py relay payment cooldown')

io.open(p, 'w', encoding='utf-8').write(src)
ast.parse(src)

print('PATCHED:', len(changes))
for c in changes: print('  -', c)
