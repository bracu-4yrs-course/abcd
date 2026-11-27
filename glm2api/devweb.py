"""Dev web v4 — THE PROXY FACTORY, showpiece edition (/dev).

Real-time 3D factory floor (Three.js r128) where the proxy's machinery is the
machinery you SEE. Visual language synthesized from a multi-model design pass
(qwen's PBR/label/smoke/roller concepts grafted onto our proven event
plumbing):

  * physically-based rendering: ACES tone mapping, sRGB output, soft
    shadows, hemisphere + key + fill lights, additive-blend glow halos
  * requests are glowing crates riding a ROLLER conveyor (spinning steel
    rollers, rails, legs) into a servo'd turntable router whose arm swings
    toward the chosen egress lane (worker tabs / relays / tor / direct)
  * the captcha foundry pulses fire, flickers a point light and vents smoke
    sprites; armed values stack in a glassy 4-slot rack
  * 6-axis robot arms (turret + shoulder + elbow + gripper) idle-sway per
    live worker tab and do a pick motion on worker_job
  * canvas-texture sprite labels float over every station; lane beacons
    pulse red on cooldowns; crates flash green/red on done/fail

Transport (unchanged from v3, proven live): SSE with ': ping' keepalive +
X-Accel-Buffering: no. Robustness: whole scene build in ONE try/catch that
degrades to feed-only; render loop has a 30-error circuit breaker.

Auth: same admin session cookie as the dashboard.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import AsyncIterator

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

from . import auth, events
from .relays import egress_pool
from .worker import worker_hub

router = APIRouter()


def _authed(request: Request) -> bool:
    return auth.valid_session(request.cookies.get(auth.COOKIE_NAME))


@router.get("/dev")
async def dev_page(request: Request):
    if not _authed(request):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    return HTMLResponse(_PAGE)


@router.get("/dev/api/snapshot")
async def dev_snapshot(request: Request):
    if not _authed(request):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    snap: dict = {}
    try:
        snap["captcha_provider"] = type(request.app.state.captcha).__name__
    except Exception:
        snap["captcha_provider"] = "?"
    try:
        st = getattr(request.app.state.captcha, "status", None)
        snap["captcha"] = st() if callable(st) else None
    except Exception:
        snap["captcha"] = None
    try:
        snap["egress"] = egress_pool.summary()
    except Exception as e:
        snap["egress"] = {"error": str(e)}
    try:
        snap["workers"] = worker_hub.summary()
    except Exception as e:
        snap["workers"] = {"error": str(e)}
    try:
        from . import db
        accts = db.list_accounts()
        snap["accounts"] = {"total": len(accts),
                             "active": sum(1 for a in accts if a["status"] == "active"),
                             "paused": sum(1 for a in accts if a.get("paused"))}
    except Exception:
        snap["accounts"] = {"total": 0, "active": 0, "paused": 0}
    return JSONResponse(snap)


@router.get("/dev/api/events")
async def dev_events(request: Request):
    """SSE stream: whole ring first, then seq-cursor diffs. ': ping' keepalive
every 12s + X-Accel-Buffering: no keep proxies from buffering the stream;
client disconnect cancels the generator."""
    if not _authed(request):
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)

    async def gen() -> AsyncIterator[bytes]:
        cursor = 0
        last_ping = time.monotonic()
        yield b"retry: 2500\n\n"
        try:
            while True:
                for ev in events.since(cursor):
                    cursor = ev["seq"]
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode()
                now = time.monotonic()
                if now - last_ping >= 12.0:
                    yield b": ping\n\n"
                    last_ping = now
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            return

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store",
                                      "X-Accel-Buffering": "no"})


# --------------------------------------------------------------------------- #
# The 3D factory page (showpiece edition)
# --------------------------------------------------------------------------- #

_PAGE = """<!doctype html>
<html><head><meta charset=utf-8>
<title>the proxy factory</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<style>
:root{--bg:#05070c;--pan:rgba(8,12,20,.8);--line:#1a2334;--mut:#7d8699;
--tx:#dfe4ee;--ok:#2ea043;--bad:#f85149;--warn:#d29922;--acc:#4f8ff7;--amber:#e3b341;
--mono:ui-monospace,'Cascadia Code',Consolas,monospace}
*{box-sizing:border-box;margin:0}
html,body{height:100%;overflow:hidden;background:var(--bg);color:var(--tx);
font:12.5px/1.45 var(--mono)}
#gl{position:fixed;inset:0;cursor:grab}
#gl:active{cursor:grabbing}
.panel{position:fixed;background:var(--pan);border:1px solid var(--line);
border-radius:10px;backdrop-filter:blur(7px);padding:10px 12px;box-shadow:0 4px 24px rgba(0,0,0,.4)}
#hud-top{top:12px;left:12px;display:flex;gap:10px;align-items:center}
.lamp{width:9px;height:9px;border-radius:50%;background:var(--bad);
box-shadow:0 0 8px var(--bad)}
.lamp.on{background:var(--ok);box-shadow:0 0 8px var(--ok);animation:pulse 2s infinite}
@keyframes pulse{50%{opacity:.35}}
#hud-top b{letter-spacing:.14em;font-size:13px}
#hud-top b span{color:var(--amber)}
#clock{color:var(--mut)}
#tiles{top:12px;right:12px;display:flex;gap:8px}
.tile{min-width:96px}
.tile h5{font-size:9px;letter-spacing:.12em;color:var(--mut);text-transform:uppercase;margin-bottom:3px}
.tile .v{font-size:16px;font-weight:700}
.tile .s{font-size:10px;color:var(--mut)}
.tile.t-warn .v{color:var(--warn)} .tile.t-ok .v{color:var(--ok)} .tile.t-bad .v{color:var(--bad)}
#feed{bottom:12px;left:12px;width:470px;max-height:32vh;display:flex;flex-direction:column}
#feed h5{font-size:9px;letter-spacing:.12em;color:var(--mut);text-transform:uppercase;margin-bottom:6px;display:flex;gap:10px;align-items:center}
#feed h5 label{cursor:pointer;display:flex;gap:4px;align-items:center;font-size:10px;text-transform:none;letter-spacing:0}
#flist{overflow-y:auto;display:flex;flex-direction:column;gap:1px}
.fl{display:flex;gap:8px;padding:2px 4px;border-radius:4px;font-size:11px}
.fl:hover{background:rgba(79,143,247,.08)}
.fl .t{color:var(--mut);flex:none}
.fl .k{flex:none;width:104px;overflow:hidden;text-overflow:ellipsis}
.fl .r{color:var(--amber);flex:none;width:52px;overflow:hidden}
.fl .d{color:var(--tx);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.fl.new{animation:fevIn .3s ease-out}
@keyframes fevIn{from{opacity:0;transform:translateY(-8px)}to{opacity:1;transform:none}}
#legend{bottom:12px;right:12px;font-size:10.5px;color:var(--mut)}
#legend div{margin-top:2px}
#legend b{color:var(--tx)}
#nogl{position:fixed;inset:0;display:none;align-items:center;justify-content:center;color:var(--mut);flex-direction:column;gap:8px}
#nogl small{color:#666;font-weight:400}
::-webkit-scrollbar{width:6px}::-webkit-scrollbar-thumb{background:var(--line);border-radius:3px}
</style></head><body>
<div id=gl></div>
<div id=nogl>WebGL unavailable — the factory needs it.<small>The HUD + event feed below still work.</small></div>

<div class="panel" id=hud-top>
 <div class=lamp id=connlamp></div>
 <b>PROXY<span>FACTORY</span></b>
 <span id=conn style=color:var(--mut)>connecting…</span>
 <span id=clock>--:--:--</span>
 <a href=/ style="color:var(--acc);text-decoration:none">← dashboard</a>
</div>

<div class="panel" id=tiles>
 <div class=tile id=t-engine><h5>engine</h5><div class=v>—</div><div class=s>requests</div></div>
 <div class=tile id=t-factory><h5>foundry</h5><div class=v>—</div><div class=s>mints</div></div>
 <div class=tile id=t-egress><h5>router</h5><div class=v>—</div><div class=s>routes</div></div>
 <div class=tile id=t-workers><h5>workers</h5><div class=v>—</div><div class=s>live</div></div>
 <div class=tile id=t-accounts><h5>accounts</h5><div class=v>—</div><div class=s>active</div></div>
</div>

<div class="panel" id=feed>
 <h5>live events <label><input type=checkbox id=pa checked style="accent-color:var(--acc)"> pause</label></h5>
 <div id=flist><div class=fl style=color:var(--mut)><span class=t></span><span class=k>waiting…</span></div></div>
</div>

<div class="panel" id=legend>
 <div><b>conveyor</b> — incoming requests</div>
 <div><b>router arm</b> — egress chosen per request</div>
 <div><b>foundry</b> — captcha factory (rack = armed values)</div>
 <div><b>red beacons</b> — lane cooling down</div>
</div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>
<script>
/* ============================== state (UNCHANGED integration points) ============================== */
var feedLines=0, paused=false;
document.getElementById('pa').onchange=function(){paused=this.checked;};
setInterval(function(){document.getElementById('clock').textContent=new Date().toTimeString().slice(0,8);},1000);

var stats={done:0,live:0,failed:0,queue:0,queueTarget:4,mints:0,mintFails:0,harvests:0,
           routes:0,cooling:0,workers:0,arms:0,accounts:0,accountsTotal:0};
var crateByReq={};

function tile(id,cls,val,sub){
 var t=document.getElementById(id); if(!t)return;
 t.className='tile'+(cls?' t-'+cls:'');
 t.querySelector('.v').textContent=val;
 if(sub!==undefined)t.querySelector('.s').textContent=sub;
}
function renderTiles(){
 tile('t-engine',stats.live>0?'':(stats.failed>0?'bad':'ok'),stats.done,
      stats.done+' done · '+stats.live+' live · '+stats.failed+' failed');
 tile('t-factory',stats.queue>0?'ok':(stats.mints>0?'warn':'bad'),stats.queue+'/'+stats.queueTarget,
      stats.mints+' mints · '+stats.mintFails+' fails · '+stats.harvests+' harvests');
 tile('t-egress',stats.cooling<stats.routes?'ok':'warn',stats.routes,
      stats.routes+' routes · '+stats.cooling+' cooling');
 tile('t-workers',stats.workers>0?'ok':'warn',stats.workers,
      stats.workers+' live tabs');
 tile('t-accounts',stats.accounts>0?'ok':'bad',stats.accounts,
      stats.accounts+' active of '+stats.accountsTotal);
}

/* ============================== event feed ============================== */
var KCOL={egress_pick:'#4f8ff7',egress_blocked:'#f85149',egress_down:'#7d8699',
 relay_dead:'#f85149',cooldown:'#d29922',request_done:'#2ea043',request_fail:'#f85149',
 account_rotate:'#e3b341',captcha_used:'#e3b341',captcha_source:'#e3b341',
 mint:'#ff8c2e',harvest:'#7ee08a',worker_connect:'#4f8ff7',
 worker_disconnect:'#7d8699',worker_job:'#4f8ff7',login:'#4f8ff7',error:'#f85149'};
function feedLine(ev){
 var box=document.getElementById('flist');
 var d=document.createElement('div');d.className='fl new';
 var rest=Object.keys(ev).filter(function(k){return ['seq','ts','kind','req'].indexOf(k)<0;})
  .map(function(k){return k+'='+(typeof ev[k]==='object'?JSON.stringify(ev[k]):ev[k]);}).join(' ');
 var t=document.createElement('span');t.className='t';t.textContent=new Date(ev.ts).toTimeString().slice(0,8);
 var k=document.createElement('span');k.className='k';k.textContent=ev.kind;k.style.color=KCOL[ev.kind]||'#dfe4ee';
 var r=document.createElement('span');r.className='r';r.textContent=ev.req||'';
 var x=document.createElement('span');x.className='d';x.textContent=rest;
 d.appendChild(t);d.appendChild(k);d.appendChild(r);d.appendChild(x);
 if(!paused){box.insertBefore(d,box.firstChild);feedLines++;while(feedLines>60){box.removeChild(box.lastChild);feedLines--;}}
}

/* ============================== three.js factory (showpiece build) ============================== */
var GL=false;
var scene=null,camera=null,renderer=null;
var lanes=[],crates=[],pulses=[],rollers=[],smoke=[],alarms=[],arms=[];
var routerArm=null,routerTarget=0,foundryFire=null,foundryLight=null,
    rackSlots=[],rackCrystals=[],pod=null;
var camTheta=0.85,camPhi=1.02,camR=44,dragging=false,autoOrbit=true;
var LANE_DEF=[
 {name:'WORKER TABS',color:0x4f8ff7,ang: 0.62},
 {name:'RELAYS',     color:0x2ea043,ang: 0.21},
 {name:'TOR',        color:0xa371f7,ang:-0.21},
 {name:'DIRECT',     color:0xe3b341,ang:-0.62}];

try{
 scene=new THREE.Scene();
 scene.fog=new THREE.FogExp2(0x05070c,0.016);
 camera=new THREE.PerspectiveCamera(52,innerWidth/innerHeight,0.1,300);
 renderer=new THREE.WebGLRenderer({antialias:true});
 renderer.setPixelRatio(Math.min(devicePixelRatio,2));
 renderer.setSize(innerWidth,innerHeight);
 renderer.setClearColor(0x05070c);
 if(THREE.ACESFilmicToneMapping!==undefined){renderer.toneMapping=THREE.ACESFilmicToneMapping;renderer.toneMappingExposure=1.05;}
 if(THREE.sRGBEncoding!==undefined){renderer.outputEncoding=THREE.sRGBEncoding;}
 renderer.shadowMap.enabled=true;
 if(THREE.PCFSoftShadowMap!==undefined)renderer.shadowMap.type=THREE.PCFSoftShadowMap;
 document.getElementById('gl').appendChild(renderer.domElement);
 GL=true;
}catch(e){GL=false;document.getElementById('nogl').style.display='flex';}

try{
 /* ---- lights: hemisphere + shadowed key + cool fill (PBR pass) ---- */
 scene.add(new THREE.HemisphereLight(0x35507a,0x0c0a06,0.55));
 var sun=new THREE.DirectionalLight(0xffe8c8,1.15);
 sun.position.set(18,34,12);sun.castShadow=true;
 sun.shadow.mapSize.width=2048;sun.shadow.mapSize.height=2048;
 sun.shadow.camera.left=-30;sun.shadow.camera.right=30;
 sun.shadow.camera.top=30;sun.shadow.camera.bottom=-30;
 sun.shadow.camera.near=1;sun.shadow.camera.far=90;sun.shadow.bias=-0.0004;
 scene.add(sun);
 var fill=new THREE.DirectionalLight(0x4a6fb5,0.35);fill.position.set(-14,18,-10);scene.add(fill);

 /* ---- reflective floor + grid ---- */
 var floor=new THREE.Mesh(new THREE.PlaneGeometry(110,110),
   new THREE.MeshStandardMaterial({color:0x0d1120,metalness:0.8,roughness:0.32}));
 floor.rotation.x=-Math.PI/2;floor.receiveShadow=true;scene.add(floor);
 var grid=new THREE.GridHelper(110,55,0x223148,0x131a2a);grid.position.y=0.02;scene.add(grid);

 /* ---- glow helper: bright core + additive halo (fake bloom, r128-safe) ---- */
 function glow(parent,geo,color,scale,op){
  var m=new THREE.Mesh(geo,new THREE.MeshBasicMaterial({color:color,transparent:true,
    opacity:op||0.22,blending:THREE.AdditiveBlending,depthWrite:false}));
  m.scale.setScalar(scale||1.6);parent.add(m);return m;
 }

 /* ---- canvas-texture label sprites ---- */
 function label(text,css){
  var c=document.createElement('canvas');c.width=512;c.height=112;
  var x=c.getContext('2d');
  x.fillStyle='rgba(8,12,24,0.82)';
  x.strokeStyle=css;x.lineWidth=3;x.fillRect(6,6,500,100);x.strokeRect(6,6,500,100);
  x.font='bold 44px "Courier New",monospace';x.fillStyle=css;
  x.textAlign='center';x.textBaseline='middle';x.fillText(text,256,58);
  var t2=new THREE.CanvasTexture(c);t2.minFilter=THREE.LinearFilter;
  var s=new THREE.Sprite(new THREE.SpriteMaterial({map:t2,transparent:true,depthWrite:false}));
  s.scale.set(8,1.75,1);return s;
 }

 /* ---- ROLLER conveyor: belt + rails + legs + 8 spinning rollers ---- */
 var belt=new THREE.Mesh(new THREE.BoxGeometry(4.6,0.24,30),
   new THREE.MeshStandardMaterial({color:0x1c2434,metalness:0.55,roughness:0.6}));
 belt.position.set(0,0.92,15);belt.castShadow=true;belt.receiveShadow=true;scene.add(belt);
 var railMat=new THREE.MeshStandardMaterial({color:0x55688a,metalness:0.85,roughness:0.28});
 [-2.3,2.3].forEach(function(rx){
  var r=new THREE.Mesh(new THREE.BoxGeometry(0.18,0.34,30),railMat);
  r.position.set(rx,1.08,15);r.castShadow=true;scene.add(r);
 });
 var legMat=new THREE.MeshStandardMaterial({color:0x3a4a66,metalness:0.7,roughness:0.4});
 [2,8,14,20,26].forEach(function(lz){
  [-1.7,1.7].forEach(function(lx){
   var l=new THREE.Mesh(new THREE.CylinderGeometry(0.09,0.13,0.92,8),legMat);
   l.position.set(lx,0.46,lz);l.castShadow=true;scene.add(l);
  });
 });
 var rollGeo=new THREE.CylinderGeometry(0.16,0.16,4.0,12);
 var rollMat=new THREE.MeshStandardMaterial({color:0x8a97b0,metalness:0.92,roughness:0.22});
 for(var i=0;i<10;i++){
  var ro=new THREE.Mesh(rollGeo,rollMat);
  ro.rotation.x=Math.PI/2;ro.position.set(0,0.74,1.4+i*2.9);scene.add(ro);rollers.push(ro);
 }
 var gate=new THREE.Mesh(new THREE.TorusGeometry(3.5,0.24,10,40),
   new THREE.MeshBasicMaterial({color:0x4f8ff7,transparent:true,opacity:0.85}));
 gate.position.set(0,2.8,24);scene.add(gate);
 var gateGlow=glow(scene,new THREE.TorusGeometry(3.5,0.24,10,40),0x4f8ff7,1.7,0.16);
 gateGlow.position.set(0,2.8,24);
 var reqL=label('REQUESTS','#7fb3ff');reqL.position.set(0,5.2,24);scene.add(reqL);

 /* ---- servo'd turntable router ---- */
 var hub=new THREE.Mesh(new THREE.CylinderGeometry(3.3,3.7,1.15,28),
   new THREE.MeshStandardMaterial({color:0x27334c,metalness:0.75,roughness:0.35}));
 hub.position.set(0,0.62,0);hub.castShadow=true;hub.receiveShadow=true;scene.add(hub);
 var hubRing=new THREE.Mesh(new THREE.TorusGeometry(3.05,0.09,8,48),
   new THREE.MeshStandardMaterial({color:0x4f8ff7,emissive:0x1c3f75,emissiveIntensity:0.7,
     metalness:0.5,roughness:0.3}));
 hubRing.rotation.x=Math.PI/2;hubRing.position.set(0,1.22,0);scene.add(hubRing);
 routerArm=new THREE.Group();routerArm.position.set(0,1.5,0);scene.add(routerArm);
 var armPivot=new THREE.Mesh(new THREE.CylinderGeometry(0.34,0.44,0.62,16),
   new THREE.MeshStandardMaterial({color:0x5b719a,metalness:0.8,roughness:0.3}));
 armPivot.castShadow=true;routerArm.add(armPivot);
 var armBar=new THREE.Mesh(new THREE.BoxGeometry(0.26,0.22,8.6),
   new THREE.MeshStandardMaterial({color:0x88a4c8,metalness:0.7,roughness:0.32,
     emissive:0x22344e,emissiveIntensity:0.4}));
 armBar.position.set(0,0.3,3.4);armBar.castShadow=true;routerArm.add(armBar);
 var armTip=new THREE.Mesh(new THREE.ConeGeometry(0.38,0.95,10),
   new THREE.MeshStandardMaterial({color:0xff8844,emissive:0xdd5511,emissiveIntensity:0.85,
     metalness:0.35,roughness:0.35}));
 armTip.rotation.x=Math.PI/2;armTip.position.set(0,0.3,8.1);armTip.castShadow=true;routerArm.add(armTip);
 var tipG=glow(routerArm,new THREE.ConeGeometry(0.38,0.95,10),0xff8844,2.1,0.2);
 tipG.rotation.x=Math.PI/2;tipG.position.set(0,0.3,8.1);
 var servo=new THREE.Mesh(new THREE.SphereGeometry(0.15,12,12),
   new THREE.MeshStandardMaterial({color:0x33ff77,emissive:0x22cc55,emissiveIntensity:1}));
 servo.position.set(0,0.72,0);routerArm.add(servo);
 var servoG=glow(routerArm,new THREE.SphereGeometry(0.15,12,12),0x33ff77,2.8,0.3);
 servoG.position.set(0,0.72,0);

 /* ---- egress lanes: track + edges + pad + beacon, with labels ---- */
 LANE_DEF.forEach(function(def,idx){
  var g=new THREE.Group();
  var track=new THREE.Mesh(new THREE.BoxGeometry(2.2,0.1,19),
    new THREE.MeshStandardMaterial({color:def.color,metalness:0.4,roughness:0.5,
      emissive:def.color,emissiveIntensity:0.14,transparent:true,opacity:0.55}));
  track.position.set(0,0.05,-10.5);track.receiveShadow=true;g.add(track);
  var edgeMat=new THREE.MeshStandardMaterial({color:def.color,metalness:0.55,roughness:0.4,
    emissive:def.color,emissiveIntensity:0.22});
  [-1.15,1.15].forEach(function(ex){
   var e=new THREE.Mesh(new THREE.BoxGeometry(0.1,0.3,19),edgeMat);
   e.position.set(ex,0.18,-10.5);g.add(e);
  });
  var pad=new THREE.Mesh(new THREE.CylinderGeometry(1.25,1.25,0.16,24),
    new THREE.MeshStandardMaterial({color:def.color,metalness:0.5,roughness:0.4,
      emissive:def.color,emissiveIntensity:0.22}));
  pad.position.set(0,0.08,-19);pad.receiveShadow=true;g.add(pad);
  var pole=new THREE.Mesh(new THREE.CylinderGeometry(0.08,0.08,3.1,8),
    new THREE.MeshStandardMaterial({color:0x33415e,metalness:0.65,roughness:0.35}));
  pole.position.set(3.1,1.55,-17);pole.castShadow=true;g.add(pole);
  var beacon=new THREE.Mesh(new THREE.CylinderGeometry(0.3,0.3,0.66,14),
    new THREE.MeshStandardMaterial({color:0xff3b30,emissive:0xff2a20,emissiveIntensity:0.15,
      metalness:0.3,roughness:0.4}));
  beacon.position.set(3.1,3.3,-17);g.add(beacon);
  var bGlow=glow(g,new THREE.CylinderGeometry(0.3,0.3,0.66,14),0xff3b30,2.0,0.14);
  bGlow.position.set(3.1,3.3,-17);
  var bLight=new THREE.PointLight(0xff4444,0,9);bLight.position.set(3.1,3.3,-17);g.add(bLight);
  var hex='000000'+def.color.toString(16);hex='#'+hex.slice(-6);
  var lab=label(def.name,hex);lab.position.set(0,5.2,-19);g.add(lab);
  g.rotation.y=def.ang;scene.add(g);
  lanes.push({group:g,def:def,beacon:beacon,beaconLight:bLight,alarmT:0});
 });

 /* ---- captcha foundry: furnace + fire + flicker + smoke + chimney ---- */
 var fg=new THREE.Group();
 var furn=new THREE.Mesh(new THREE.BoxGeometry(6.2,5.2,5.6),
   new THREE.MeshStandardMaterial({color:0x3a2a1c,metalness:0.45,roughness:0.72}));
 furn.position.y=2.6;furn.castShadow=true;furn.receiveShadow=true;fg.add(furn);
 foundryFire=new THREE.Mesh(new THREE.BoxGeometry(4.4,2.6,0.3),
   new THREE.MeshStandardMaterial({color:0xff4400,emissive:0xff4400,emissiveIntensity:0.8,
     roughness:0.9}));
 foundryFire.position.set(0,1.9,2.9);fg.add(foundryFire);
 var fireG1=glow(fg,new THREE.BoxGeometry(4.4,2.6,0.3),0xff6600,1.9,0.28);
 fireG1.position.set(0,1.9,2.95);
 var fireG2=glow(fg,new THREE.BoxGeometry(4.4,2.6,0.3),0xff3300,3.0,0.13);
 fireG2.position.set(0,1.9,3.0);
 foundryLight=new THREE.PointLight(0xff6622,1.7,16);foundryLight.position.set(0,2.4,4.6);fg.add(foundryLight);
 var chim=new THREE.Mesh(new THREE.CylinderGeometry(0.55,0.7,4.4,14),
   new THREE.MeshStandardMaterial({color:0x33241a,metalness:0.5,roughness:0.65}));
 chim.position.set(-1.9,7.2,0);chim.castShadow=true;fg.add(chim);
 /* smoke: soft radial-gradient billboard sprites recycling upward */
 var smokeTex=(function(){
  var c=document.createElement('canvas');c.width=64;c.height=64;
  var x=c.getContext('2d');
  var g2=x.createRadialGradient(32,32,0,32,32,32);
  g2.addColorStop(0,'rgba(190,190,215,0.85)');
  g2.addColorStop(0.45,'rgba(140,140,165,0.35)');
  g2.addColorStop(1,'rgba(100,100,125,0)');
  x.fillStyle=g2;x.fillRect(0,0,64,64);
  return new THREE.CanvasTexture(c);
 })();
 for(var s=0;s<14;s++){
  var sm=new THREE.Sprite(new THREE.SpriteMaterial({map:smokeTex,transparent:true,
    opacity:0,depthWrite:false}));
  sm.scale.set(1.6,1.6,1);fg.add(sm);
  smoke.push({sp:sm,age:Math.random()*4,max:3+Math.random()*2.5,
              vx:(Math.random()-0.5)*0.28,vy:0.85+Math.random()*0.5,vz:(Math.random()-0.5)*0.28});
 }
 fg.position.set(16,0,-7);scene.add(fg);
 var fL=label('CAPTCHA FOUNDRY','#ff8844');fL.position.set(16,11.2,-7);scene.add(fL);

 /* ---- value rack: steel frame + glassy slots ---- */
 var rackF=new THREE.Mesh(new THREE.BoxGeometry(0.34,3.4,5.2),
   new THREE.MeshStandardMaterial({color:0x445566,metalness:0.7,roughness:0.3}));
 rackF.position.set(10.6,1.7,1.4);rackF.castShadow=true;scene.add(rackF);
 for(var q=0;q<4;q++){
  var slot=new THREE.Mesh(new THREE.BoxGeometry(1.5,0.62,1.15),
    new THREE.MeshStandardMaterial({color:0x88ccff,metalness:0.15,roughness:0.08,
      transparent:true,opacity:0.26,emissive:0x4488ff,emissiveIntensity:0.12}));
  slot.position.set(11.6,0.8+q*0.78,-0.9+q*1.05);scene.add(slot);rackSlots.push(slot);
  var cry=new THREE.Mesh(new THREE.OctahedronGeometry(0.34),
    new THREE.MeshStandardMaterial({color:0xaaddff,emissive:0x4488ff,emissiveIntensity:0.9,
      metalness:0.2,roughness:0.15}));
  cry.position.copy(slot.position);cry.visible=false;scene.add(cry);rackCrystals.push(cry);
 }
 var rL=label('VALUE RACK','#88ccff');rL.position.set(11.6,5.4,1.2);scene.add(rL);

 /* ---- harvest pod ---- */
 var podBase=new THREE.Mesh(new THREE.CylinderGeometry(1.7,1.95,0.4,24),
   new THREE.MeshStandardMaterial({color:0x445566,metalness:0.6,roughness:0.35}));
 podBase.position.set(16,0.2,6);podBase.castShadow=true;scene.add(podBase);
 var podCol=new THREE.Mesh(new THREE.CylinderGeometry(0.16,0.16,3.4,10),
   new THREE.MeshStandardMaterial({color:0x556688,metalness:0.75,roughness:0.25}));
 podCol.position.set(16,1.9,6);podCol.castShadow=true;scene.add(podCol);
 pod=new THREE.Mesh(new THREE.SphereGeometry(1.05,18,18),
   new THREE.MeshStandardMaterial({color:0x44ffaa,emissive:0x1d8f5c,emissiveIntensity:0.5,
     metalness:0.25,roughness:0.15,transparent:true,opacity:0.82}));
 pod.position.set(16,4.4,6);pod.castShadow=true;scene.add(pod);
 var podG=glow(scene,new THREE.SphereGeometry(1.05,18,18),0x44ffaa,1.8,0.16);
 podG.position.set(16,4.4,6);pod.userData.glowMesh=podG;
 pod.userData.drop=0;pod.userData.rise=1;pod.userData.gy=4.4;
 var hL=label('HARVEST POD','#44ffaa');hL.position.set(16,6.6,6);scene.add(hL);

 /* ---- 6-axis robot arms (up to 3, one per modeled worker) ---- */
 for(var a=0;a<3;a++){
  var holder=new THREE.Group();holder.rotation.y=LANE_DEF[0].ang;scene.add(holder);
  var arm=new THREE.Group();arm.position.set(-2.6+a*2.6,1.15,-13.2);holder.add(arm);
  var b1=new THREE.Mesh(new THREE.CylinderGeometry(0.62,0.78,0.5,14),
    new THREE.MeshStandardMaterial({color:0x2c3a55,metalness:0.7,roughness:0.35}));
  b1.position.y=0.25;b1.castShadow=true;arm.add(b1);
  var turret=new THREE.Group();turret.position.y=0.55;arm.add(turret);
  var t2=new THREE.Mesh(new THREE.CylinderGeometry(0.34,0.42,0.44,12),
    new THREE.MeshStandardMaterial({color:0x51698f,metalness:0.72,roughness:0.3}));
  t2.castShadow=true;turret.add(t2);
  var shoulder=new THREE.Group();shoulder.position.y=0.35;turret.add(shoulder);
  var up=new THREE.Mesh(new THREE.BoxGeometry(0.34,2.5,0.3),
    new THREE.MeshStandardMaterial({color:0x6f88ad,metalness:0.6,roughness:0.35}));
  up.position.y=1.25;up.castShadow=true;shoulder.add(up);
  var elbow=new THREE.Group();elbow.position.y=2.5;shoulder.add(elbow);
  var fore=new THREE.Mesh(new THREE.BoxGeometry(0.26,2.0,0.24),
    new THREE.MeshStandardMaterial({color:0x8398b8,metalness:0.6,roughness:0.35}));
  fore.position.y=1.0;fore.castShadow=true;elbow.add(fore);
  var grip=new THREE.Group();grip.position.y=2.0;elbow.add(grip);
  var gm=new THREE.MeshStandardMaterial({color:0xaebdd4,metalness:0.75,roughness:0.25});
  var gA=new THREE.Mesh(new THREE.BoxGeometry(0.1,0.5,0.08),gm);gA.position.set(-0.12,0.26,0);grip.add(gA);
  var gB=new THREE.Mesh(new THREE.BoxGeometry(0.1,0.5,0.08),gm);gB.position.set(0.12,0.26,0);grip.add(gB);
  var led=new THREE.Mesh(new THREE.SphereGeometry(0.09,10,10),
    new THREE.MeshStandardMaterial({color:0x44ff88,emissive:0x22cc55,emissiveIntensity:0.9}));
  led.position.set(0.42,0.2,0);arm.add(led);
  holder.visible=false;
  arms.push({holder:holder,turret:turret,shoulder:shoulder,elbow:elbow,
             gripA:gA,gripB:gB,swing:0,phase:Math.random()*6.28});
 }

 /* ---- camera controls: drag orbit + wheel zoom + touch ---- */
 var cv=renderer.domElement;
 cv.addEventListener('mousedown',function(e){dragging=true;autoOrbit=false;});
 addEventListener('mouseup',function(){dragging=false;});
 addEventListener('mousemove',function(e){
  if(!dragging)return;
  camTheta-=e.movementX*0.0042;
  camPhi=Math.max(0.22,Math.min(1.38,camPhi-e.movementY*0.0032));
 });
 cv.addEventListener('wheel',function(e){camR=Math.max(20,Math.min(85,camR+e.deltaY*0.032));e.preventDefault();},{passive:false});
 var lastTouch=0;
 cv.addEventListener('touchstart',function(e){
  if(e.touches.length===1){dragging=true;autoOrbit=false;}
  else if(e.touches.length===2){
   var dx=e.touches[0].clientX-e.touches[1].clientX,dy=e.touches[0].clientY-e.touches[1].clientY;
   lastTouch=Math.sqrt(dx*dx+dy*dy);
  }
  e.preventDefault();
},{passive:false});
 cv.addEventListener('touchmove',function(e){
  if(e.touches.length===1&&dragging){
   camTheta-=(e.touches[0].clientX-(e._lx||e.touches[0].clientX))*0.006;
   e._lx=e.touches[0].clientX;
  }else if(e.touches.length===2&&lastTouch){
   var dx=e.touches[0].clientX-e.touches[1].clientX,dy=e.touches[0].clientY-e.touches[1].clientY;
   var d=Math.sqrt(dx*dx+dy*dy);
   camR=Math.max(20,Math.min(85,camR-(d-lastTouch)*0.12));lastTouch=d;
  }
  e.preventDefault();
},{passive:false});
 cv.addEventListener('touchend',function(){dragging=false;lastTouch=0;});
 addEventListener('resize',function(){
  camera.aspect=innerWidth/innerHeight;camera.updateProjectionMatrix();
  renderer.setSize(innerWidth,innerHeight);});
}catch(e){
 /* scene build failed — degrade to feed-only, never kill the HUD/SSE */
 GL=false;document.getElementById('nogl').style.display='flex';
}

function laneOf(egressKey){
 if(!egressKey)return 1;
 if(egressKey.indexOf('worker')===0)return 0;
 if(egressKey.indexOf('tor')===0)return 2;
 if(egressKey.indexOf('relay:')===0)return 1;
 return 3;
}
function spawnPulse(pos,color){
 if(!GL)return;
 var m=new THREE.Mesh(new THREE.TorusGeometry(1,0.1,8,30),
   new THREE.MeshBasicMaterial({color:color,transparent:true,opacity:0.9,
     blending:THREE.AdditiveBlending,depthWrite:false}));
 m.position.copy(pos);m.rotation.x=Math.PI/2;scene.add(m);
 pulses.push({m:m,t:0});
}

/* ============================== event -> factory (UNCHANGED integration points) ============================== */
function onEvent(ev){
 feedLine(ev);
 if(!GL)return;
 var k=ev.kind;
 if(k==='egress_pick'){
  if(Object.keys(crateByReq).length<26&&ev.req){
   var c=new THREE.Mesh(new THREE.BoxGeometry(1.7,1.7,1.7),
     new THREE.MeshStandardMaterial({color:0x9fd0ff,emissive:0x16283f,emissiveIntensity:0.55,
       metalness:0.45,roughness:0.35}));
   c.castShadow=true;
   c.position.set((Math.random()-0.5)*2.4,2.15,23);scene.add(c);
   var crate={mesh:c,state:'belt',t:0,lane:laneOf(ev.egress),req:ev.req,
              ingot:null,flash:0,spin:0};
   crateByReq[ev.req]=crate;crates.push(crate);
  }
  routerTarget=laneOf(ev.egress);
  stats.live++;renderTiles();
 }
 if(k==='captcha_used'&&ev.req&&crateByReq[ev.req]){
  var cr=crateByReq[ev.req];
  if(!cr.ingot){
   var in1=new THREE.Mesh(new THREE.TorusGeometry(0.62,0.09,8,26),
     new THREE.MeshStandardMaterial({color:0xffc94d,emissive:0xdd9922,emissiveIntensity:0.95}));
   in1.rotation.x=Math.PI/2;in1.position.y=1.55;cr.mesh.add(in1);cr.ingot=in1;
  }
 }
 if(k==='mint'||k==='mint_fail'){
  if(k==='mint'){stats.mints++;spawnPulse(new THREE.Vector3(16,3,-4),0xff8c2e);}
  else{stats.mintFails++;spawnPulse(new THREE.Vector3(16,3,-4),0xf85149);}
  if(foundryFire)foundryFire.material.emissiveIntensity=1.6;
  renderTiles();
 }
 if(k==='harvest'){
  if(ev.ok){stats.harvests++;if(pod){pod.userData.drop=1;}spawnPulse(new THREE.Vector3(16,7,-7),0x7ee08a);}
  renderTiles();
 }
 if(k==='cooldown'){
  var li=laneOf(ev.egress||'');
  if(lanes[li])lanes[li].alarmT=10;
  spawnPulse(new THREE.Vector3(0,2,0),0xd29922);
 }
 if(k==='worker_job'){var a0=arms[0];if(a0)a0.swing=1.2;}
 if(k==='request_done'||k==='request_fail'){
  var c2=crateByReq[ev.req];
  if(c2){c2.flash=k==='request_done'?1:-1;c2.state='exit';}
  stats.live=Math.max(0,stats.live-1);
  if(k==='request_done')stats.done++;else stats.failed++;
  renderTiles();
 }
 if(k==='account_rotate'&&ev.req&&crateByReq[ev.req]){crateByReq[ev.req].spin=1.5;}
}

/* ============================== animation loop (with circuit breaker) ============================== */
var lastT=performance.now(),glErrs=0;
function tick(now){
 requestAnimationFrame(tick);
 if(!GL)return;
 try{
 var dt=Math.min(0.05,(now-lastT)/1000);lastT=now;
 var t=now/1000;
 /* rollers spin, belt feel */
 for(var i=0;i<rollers.length;i++)rollers[i].rotation.z+=dt*3.4;
 /* router arm: shortest-path swing */
 if(routerArm){
  var want=LANE_DEF[routerTarget]?LANE_DEF[routerTarget].ang:0;
  var cur=routerArm.rotation.y;
  var d=want-cur;while(d>Math.PI)d-=2*Math.PI;while(d<-Math.PI)d+=2*Math.PI;
  routerArm.rotation.y=cur+d*Math.min(1,dt*4.5);
 }
 /* crates: belt -> lane -> park -> exit */
 for(var j=crates.length-1;j>=0;j--){
  var cr=crates[j],m=cr.mesh;
  if(cr.state==='belt'){
   m.position.z-=dt*6.5;
   m.rotation.y+=dt*0.7;
   if(cr.spin>0){cr.spin-=dt;m.rotation.x+=dt*6;}
   if(m.position.z<=0){cr.state='lane';cr.t=0;cr.baseAng=LANE_DEF[cr.lane].ang;}
  }else if(cr.state==='lane'){
   cr.t+=dt/2.2;
   var dist=Math.min(1,cr.t)*18;
   var ang=cr.baseAng;
   m.position.x=Math.sin(ang)*-dist;
   m.position.z=Math.cos(ang)*-dist;
   m.position.y=2.15-Math.min(1,cr.t)*1.05;
   m.rotation.y+=dt*0.7;
   if(cr.t>=1)cr.state='park';
  }else if(cr.state==='park'){
   m.rotation.y+=dt*0.3;
  }
  if(cr.state==='exit'){
   m.position.y+=dt*2.2;
   m.scale.multiplyScalar(1-dt*1.4);
   if(m.scale.x<0.08){
    scene.remove(m);if(crateByReq[cr.req]===cr)delete crateByReq[cr.req];
    crates.splice(j,1);continue;
   }
  }
  if(cr.flash){
   m.material.emissive.setHex(cr.flash>0?0x2ea043:0xf85149);
   m.material.emissiveIntensity=1.5;
   cr.flash*=(1-dt*2);if(Math.abs(cr.flash)<0.05){cr.flash=0;m.material.emissiveIntensity=.55;m.material.emissive.setHex(0x16283f);}
  }
  if(cr.ingot){cr.ingot.rotation.z=t*2.4;cr.ingot.position.y=1.55+Math.sin(t*3+cr.lane)*0.14;}
 }
 /* pulses */
 for(var p=pulses.length-1;p>=0;p--){
  var pu=pulses[p];pu.t+=dt;
  pu.m.scale.setScalar(1+pu.t*6);pu.m.material.opacity=Math.max(0,0.9-pu.t*0.9);
  if(pu.t>1){scene.remove(pu.m);pulses.splice(p,1);}
 }
 /* lane beacons */
 lanes.forEach(function(ln){
  if(ln.alarmT>0){
   ln.alarmT-=dt;
   var bl=(Math.sin(now/85)+1)/2;
   ln.beacon.material.emissiveIntensity=0.2+bl*1.1;
   ln.beaconLight.intensity=0.4+bl*1.8;
   ln.beacon.rotation.y+=dt*7;
  }else{ln.beacon.material.emissiveIntensity=0.15;ln.beaconLight.intensity=0;}
 });
 /* foundry fire flicker + smoke */
 if(foundryFire){
  var base=0.62+Math.sin(t*3.7)*0.14+Math.sin(t*7.1)*0.09;
  foundryFire.material.emissiveIntensity=Math.max(0.3,base+ (foundryFire.material.emissiveIntensity>1.2?(foundryFire.material.emissiveIntensity-1.2)*Math.max(0,1-dt*2):0));
 }
 if(foundryLight)foundryLight.intensity=1.45+Math.sin(t*5.3)*0.5;
 for(var s2=smoke.length-1;s2>=0;s2--){
  var sp=smoke[s2];sp.age+=dt;
  if(sp.age>=sp.max){
   sp.age=0;sp.sp.position.set(16-1.9,9.4,-7);
   sp.vx=(Math.random()-0.5)*0.28;sp.vy=0.85+Math.random()*0.5;sp.vz=(Math.random()-0.5)*0.28;
  }
  var life=sp.age/sp.max;
  sp.sp.position.x+=sp.vx*dt;sp.sp.position.y+=sp.vy*dt;sp.sp.position.z+=sp.vz*dt;
  sp.sp.material.opacity=(life<0.12?life/0.12:1-life)*0.42;
  sp.sp.material.rotation=sp.age*0.5;
  var sc=0.9+life*2.1;sp.sp.scale.set(sc,sc,1);
 }
 /* harvest pod drop/rise + glow follow */
 if(pod){
  if(pod.userData.drop){
   pod.position.y-=dt*7.5;
   if(pod.position.y<=1.6){pod.position.y=1.6;pod.userData.drop=0;pod.userData.rise=1;}
  }else if(pod.userData.rise){
   pod.position.y+=dt*2.6;
   if(pod.position.y>=4.4){pod.position.y=4.4;pod.userData.rise=0;}
  }else{
   pod.position.y=4.4+Math.sin(t*1.3)*0.25;
  }
  pod.rotation.y+=dt*0.7;
  if(pod.userData.glowMesh)pod.userData.glowMesh.position.y=pod.position.y;
 }
 /* robot arms: idle sway + pick swing */
 arms.forEach(function(a,i){
  a.holder.visible=i<stats.arms;
  if(a.swing>0){
   a.swing-=dt;
   var pp=Math.min(1,(1.2-a.swing)/1.2);
   if(pp<0.35){a.shoulder.rotation.x=-0.24-(pp/0.35)*0.8;a.elbow.rotation.x=0.45+(pp/0.35)*0.5;}
   else if(pp<0.55){a.gripA.position.x=-0.12-((pp-0.35)/0.2)*0.06;a.gripB.position.x=0.12+((pp-0.35)/0.2)*0.06;}
   else{var lp=(pp-0.55)/0.45;a.shoulder.rotation.x=-1.04+lp*0.8;a.elbow.rotation.x=0.95-lp*0.5;}
   a.turret.rotation.y=Math.sin(now/120+i)*0.3;
  }else{
   a.turret.rotation.y=Math.sin(t*0.55+a.phase)*0.22;
   a.shoulder.rotation.x=-0.24+Math.sin(t*0.7+a.phase)*0.09;
   a.elbow.rotation.x=0.45+Math.sin(t*0.62+a.phase)*0.09;
   a.gripA.position.x=-0.12;a.gripB.position.x=0.12;
  }
 });
 /* rack slots glow by queue depth; armed values float as energy crystals */
 rackSlots.forEach(function(s3,q2){var on=q2<stats.queue;
  s3.material.opacity=on?0.72:0.18;s3.material.emissiveIntensity=on?0.7:0.1;});
 rackCrystals.forEach(function(c3,q3){c3.visible=q3<stats.queue;
  if(c3.visible){c3.rotation.y=t*1.6+q3;c3.position.y=rackSlots[q3].position.y+Math.sin(t*2.2+q3*1.7)*0.1;}});
 /* camera */
 if(autoOrbit)camTheta+=dt*0.045;
 camera.position.set(
  Math.sin(camTheta)*Math.sin(camPhi)*camR,
  Math.cos(camPhi)*camR,
  Math.cos(camTheta)*Math.sin(camPhi)*camR);
 camera.lookAt(2,2.4,-2);
 renderer.render(scene,camera);
 }catch(e){
  if(++glErrs>30){GL=false;document.getElementById('nogl').style.display='flex';}
 }
}
if(GL)requestAnimationFrame(tick);

/* ============================== SSE + snapshot (UNCHANGED integration points) ============================== */
var es=new EventSource('/dev/api/events');
es.onopen=function(){
 document.getElementById('conn').textContent='● live';
 document.getElementById('connlamp').classList.add('on');
};
es.onerror=function(){
 document.getElementById('conn').textContent='reconnecting…';
 document.getElementById('connlamp').classList.remove('on');
};
es.onmessage=function(m){
 try{var ev=JSON.parse(m.data);}catch(e){return;}
 onEvent(ev);
};
function snap(){
 fetch('/dev/api/snapshot').then(function(r){return r.json();}).then(function(s){
  var f=s.captcha||{},e=s.egress||{},w=s.workers||{},a=s.accounts||{};
  stats.queue=f.queue||0;stats.queueTarget=f.queue_target||4;
  stats.mints=f.mints||0;stats.mintFails=f.mint_fails||0;stats.harvests=f.harvests||0;
  var cs=e.candidates||[];
  stats.routes=cs.length;
  stats.cooling=cs.filter(function(c){return c.cooldown>0;}).length;
  stats.workers=w.live||0;
  stats.arms=Math.min(3,w.live||0);   /* 3 robot arms modeled; tile shows the true count */
  stats.accounts=a.active||0;stats.accountsTotal=a.total||0;
  renderTiles();
 }).catch(function(){});
}
snap();setInterval(snap,2500);
</script>
</body></html>"""
