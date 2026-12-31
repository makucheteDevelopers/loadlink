#!/usr/bin/env python3
"""LoadLink: run `python3 loadlink.py`, then open http://localhost:8000. No packages to install.
The browser needs network access to cdnjs (Leaflet), OpenStreetMap tiles and OSRM routing; if
offline, the map won't load and distances fall back to straight-line estimates."""
import base64, copy, hashlib, json, math, os, re, secrets, sqlite3, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

C = {"Harare":(-17.829,31.053),"Bulawayo":(-20.15,28.583),"Mutare":(-18.97,32.67),"Gweru":(-19.45,29.817),"Masvingo":(-20.074,30.833),"Kwekwe":(-18.928,29.815),"Beitbridge":(-22.217,30),"Chiredzi":(-21.05,31.667),"Chinhoyi":(-17.367,30.2),"Victoria Falls":(-17.933,25.833),"Johannesburg":(-26.204,28.047),"Lusaka":(-15.387,28.323),"Beira":(-19.833,34.85)}
TYPES = {"Flatbed":1, "Enclosed":1.1, "Refrigerated":1.3, "Tanker":1.25}
CARRIERS = ("driver", "company")
DEAD = ("open", "rejected", "refunded")
LOCK, SESSIONS, FAILS = threading.Lock(), {}, {}
DB = sqlite3.connect(os.environ.get("LOADLINK_DB", "loadlink.db"), check_same_thread=False)

class Bad(Exception): pass
def need(ok, msg="That action is not allowed."):
    if not ok: raise Bad(msg)
def num(x, lo, hi):
    try: x = float(x)
    except (TypeError, ValueError): raise Bad("Enter a valid number.")
    need(lo <= x <= hi, "Number is out of range."); return x
def intnum(x, lo, hi):
    try: x = float(x)
    except (TypeError, ValueError): raise Bad("Enter a whole number.")
    need(x == int(x), "Enter a whole number.")
    x = int(x); need(lo <= x <= hi, "Number is out of range."); return x
def text(x, n=200):
    x = str(x or "").strip(); need(0 < len(x) <= n, "A field is empty or too long."); return x
def digest(pin, salt): return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()
def account(S, name, pin, role, city, phone):
    salt = secrets.token_hex(16); S["n"] += 1
    S["users"].append(dict(id=S["n"], name=name, salt=salt, hash=digest(pin, salt), role=role, city=city, phone=phone, ok=role=="admin", fleet=[]))
    return S["n"]
def store(S):
    with DB: DB.execute("REPLACE INTO kv VALUES(1,?)", (json.dumps(S),))
def init():
    DB.execute("CREATE TABLE IF NOT EXISTS kv(id INTEGER PRIMARY KEY, data TEXT)")
    row = DB.execute("SELECT data FROM kv").fetchone()
    if row: return json.loads(row[0])
    S = dict(n=0, users=[], loads=[], offers=[])
    pw = os.environ.get("ADMIN_PASSWORD") or secrets.token_urlsafe(9)
    account(S, "Super Admin", pw, "admin", "Harare", ""); store(S)
    print(f"\n  First run. Admin name: Super Admin   password: {pw}   (write it down)\n", flush=True)
    return S

def get(S, table, i):
    for x in S[table]:
        if x["id"] == i: return x
    raise Bad("Record not found.")
def filled(S, lid): return sum(o["t"] for o in S["offers"] if o["load"] == lid and o["st"] not in DEAD)

def note(S, uid, msg):
    S.setdefault("notes", []).append(dict(to=uid, x=msg, at=time.strftime("%d %b %H:%M"), read=False))
    S["notes"] = S["notes"][-2000:]

def road(a, b):
    try:
        u = f"https://router.project-osrm.org/route/v1/driving/{a[1]},{a[0]};{b[1]},{b[0]}?overview=false"
        with urllib.request.urlopen(u, timeout=6) as r: return round(json.load(r)["routes"][0]["distance"]/1000), False
    except Exception:
        x = math.radians(b[1]-a[1])*math.cos(math.radians((a[0]+b[0])/2)); y = math.radians(b[0]-a[0])
        return round(math.hypot(x, y)*6371*1.3), True

def view(S, me):
    """Only send each person what they are allowed to see."""
    admin = me["role"] == "admin"
    loads = {l["id"]: l for l in S["loads"]}
    offers = [dict(o) for o in S["offers"] if admin or me["id"] in (o["by"], loads[o["load"]]["by"])]
    seen = {l["id"] for l in S["loads"] if admin or l["by"] == me["id"] or (me["role"] in CARRIERS and not l.get("cancelled") and filled(S, l["id"]) < l["t"])} | {o["load"] for o in offers}
    seen_ids = {me["id"]} | {loads[i]["by"] for i in seen}
    phone_ids = {me["id"]}
    for o in offers:
        client = loads[o["load"]]["by"]
        seen_ids.add(o["by"])
        if o["st"] not in ("open", "rejected"): phone_ids |= {o["by"], client}
        if me["id"] != client: o.pop("code", None)
    out = [dict(l, filled=filled(S, l["id"])) for l in S["loads"] if l["id"] in seen]
    users = []
    for u in S["users"]:
        if not admin and u["id"] not in seen_ids: continue
        ratings = [n for o in S["offers"] for by, n in o.get("rate", {}).items()
                   if int(by) != u["id"] and u["id"] in (o["by"], loads[o["load"]]["by"])]
        d = {k: u[k] for k in ("id", "name", "role", "ok", "city")}
        d["stars"] = f"{sum(ratings)/len(ratings):.1f}" if ratings else ""
        if admin or u["id"] == me["id"]: d["fleet"] = u["fleet"]
        if admin or u["id"] in phone_ids: d["phone"] = u["phone"]
        if admin: d["off"] = u.get("off", False)
        users.append(d)
    return dict(me=next(u for u in users if u["id"] == me["id"]), users=users, loads=out, offers=offers, notes=[n for n in S.get("notes", []) if n["to"] == me["id"]][::-1][:50])

def act(S, me, a, d):
    role, uid = me["role"], me["id"]
    def new(table, **kw):
        S["n"] += 1; S[table].append(dict(id=S["n"], **kw))
    if a == "post":
        need(role == "client")
        f, t, w, ty = d["from"], d["to"], num(d["t"], .1, 100000), d["type"]
        goods = str(d.get("goods") or "").strip()
        need(goods, "Describe the goods.")
        haz = d.get("haz") is True
        need(f in C and t in C and f != t and ty in TYPES, "Pick two different places and a truck type.")
        k, est = d["road"]
        price = round(50 + k*w*.1*TYPES[ty]*(1.2 if haz else 1) + k*.05*math.ceil(w/30))
        new("loads", by=uid, **{"from": f}, to=t, t=w, goods=text(goods), km=k, est=est, type=ty, haz=haz, price=price, date=str(d.get("date") or "") if re.fullmatch(r"\d{4}-\d\d-\d\d", str(d.get("date"))) else "", info=str(d.get("info") or "")[:300])
        for u in S["users"]:
            if u["role"] in CARRIERS and u["ok"]: note(S, u["id"], f"New load: {f} to {t}, {w:g} t")
    elif a == "bid":
        need(role in CARRIERS and me["ok"], "Your account is still being verified by an admin.")
        l = get(S, "loads", d["id"])
        need(not l.get("cancelled"), "This load was cancelled.")
        left = l["t"] - filled(S, l["id"]); need(left > 0, "This load is already full.")
        t, p = num(d["t"], .1, left), num(d["price"], 1, 1e8)
        need(not any(o["load"] == l["id"] and o["by"] == uid and o["st"] == "open" for o in S["offers"]), "You already have an open offer.")
        new("offers", load=l["id"], by=uid, t=t, price=p, turn="client", st="open", msgs=[])
        note(S, l["by"], f"{me['name']} offered ${p:g} for {t:g} t")
    elif a == "truck":
        need(role in CARRIERS)
        need(all(re.fullmatch(r"\d{4}-\d\d-\d\d", str(d[k])) for k in ("ins", "fit")), "Enter both expiry dates.")
        me["fleet"].append(dict(reg=text(d["reg"], 20), cap=num(d["cap"], .5, 100), lic=text(d["lic"], 30), ins=d["ins"], fit=d["fit"]))
    elif a == "verify":
        need(role == "admin"); get(S, "users", d["id"])["ok"] = True; note(S, d["id"], "Your account is verified.")
    elif a == "suspend":
        need(role == "admin" and d["id"] != uid); u = get(S, "users", d["id"]); u["off"] = not u.get("off", False)
    elif a == "pin":
        need(secrets.compare_digest(me["hash"], digest(text(d["old"], 100), me["salt"])), "Current PIN is wrong.")
        new_pin = text(d["new"], 100); need(len(new_pin) >= 6, "PIN needs at least 6 characters.")
        me["salt"] = secrets.token_hex(16); me["hash"] = digest(new_pin, me["salt"])
    elif a == "read":
        for n in S.get("notes", []):
            if n["to"] == uid: n["read"] = True
    elif a == "cancel":
        l = get(S, "loads", d["id"]); need(uid == l["by"] or role == "admin")
        need(not l.get("cancelled") and filled(S, l["id"]) == 0, "A load with accepted offers cannot be cancelled.")
        l["cancelled"] = True
        for o in S["offers"]:
            if o["load"] == l["id"] and o["st"] == "open": o["st"] = "rejected"; note(S, o["by"], "A load you bid on was cancelled.")
    else:
        o = get(S, "offers", d["id"]); l = get(S, "loads", o["load"])
        client, carrier, st = uid == l["by"], uid == o["by"], o["st"]
        party = client or carrier
        turn = st == "open" and (client if o["turn"] == "client" else carrier)
        live = st in ("held", "loaded")
        def say(x): o["msgs"].append(dict(by=uid, x=x))
        if a == "counter":
            need(turn); o["price"] = num(d["price"], 1, 1e8); say(f"Counter offer: ${o['price']:g}"); o["turn"] = "carrier" if client else "client"
        elif a == "accept":
            need(turn); need(o["t"] <= l["t"] - filled(S, l["id"]), "Not enough weight left on this load.")
            need(d.get("price") == o["price"], "The price changed. Check it and accept again."); o["st"] = "accepted"
        elif a == "reject": need(turn); o["st"] = "rejected"
        elif a == "send":
            need(party and st != "rejected"); x = text(d["x"], 500)
            if st == "open": x = re.sub(r"\+?\d(?:[\s\-.()]*\d){6,}", "[number hidden until accepted]", x)
            say(x)
        elif a == "pay": need(client and st == "accepted"); o.update(st="held", code=f"{secrets.randbelow(10**6):06d}", tries=0)
        elif a == "loaded": need(client and st == "held"); o["st"] = "loaded"
        elif a == "deliver":
            need(carrier and live); need(o["tries"] < 5, "Too many wrong codes. Raise a dispute.")
            if str(d["code"]) == o["code"]: o["st"] = "released"
            else: o["tries"] += 1; return "That code does not match."
        elif a == "dispute": need(party and live); say("Dispute: " + text(d["x"])); o["st"] = "disputed"
        elif a == "settle": need(role == "admin" and st == "disputed" and d["st"] in ("released", "refunded")); o["st"] = d["st"]
        elif a == "rate":
            need(party and st in ("released", "refunded") and str(uid) not in o.get("rate", {}))
            o.setdefault("rate", {})[str(uid)] = intnum(d["n"], 1, 5)
        elif a == "locate": need(carrier and live); o["pos"] = [num(d["lat"], -90, 90), num(d["lon"], -180, 180)]
        elif a == "photo":
            need(carrier and live); p = str(d["photo"])
            need(len(p) < 200_000 and re.fullmatch(r"data:image/jpeg;base64,[A-Za-z0-9+/=]+", p), "Photo is too large or invalid."); o["photo"] = p
        else: raise Bad("Unknown action.")
        if a in ("counter", "accept", "reject", "send", "pay", "loaded", "deliver", "dispute", "settle"):
            for x in {l["by"], o["by"]} - {uid}: note(S, x, f"{l['from']} to {l['to']}: {'new message' if a == 'send' else o['st']}")

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, code, body, kind="application/json", cookie=None):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(body))); self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if cookie is not None: self.send_header("Set-Cookie", f"sid={cookie}; HttpOnly; SameSite=Strict; Path=/{'; Secure' if self.headers.get('X-Forwarded-Proto') == 'https' else ''}")
        self.end_headers(); self.wfile.write(body)
    def sid(self):
        m = re.search(r"sid=([\w-]+)", self.headers.get("Cookie", "")); return m.group(1) if m else ""
    def do_GET(self):
        if self.path == "/": return self.reply(200, PAGE, "text/html; charset=utf-8")
        if self.path != "/api/state": return self.reply(404, {"error": "Not found"})
        with LOCK:
            uid = SESSIONS.get(self.sid())
            if not uid: return self.reply(200, {"me": None})
            try: u = get(S, "users", uid)
            except Bad:
                SESSIONS.pop(self.sid(), None)
                return self.reply(200, {"me": None})
            self.reply(200, view(S, u))
    def do_POST(self):
        global S
        try:
            n = int(self.headers.get("Content-Length", 0))
            need(0 <= n < 300_000 and self.headers.get("Content-Type", "").startswith("application/json"), "Bad request.")
            d = json.loads(self.rfile.read(n) or b"{}"); a = self.path.removeprefix("/api/")
            if a == "post":
                need(d.get("from") in C and d.get("to") in C, "Unknown place.")
                d["road"] = road(C[d["from"]], C[d["to"]])
            with LOCK:
                T = copy.deepcopy(S); cookie = error = new_session = None; uid = None
                if a in ("login", "register"):
                    name, pin = text(d.get("name"), 60), text(d.get("pin"), 100)
                    u = next((u for u in T["users"] if u["name"].lower() == name.lower()), None)
                    if a == "register":
                        phone = re.sub(r"\D", "", str(d.get("phone", "")))
                        need(not u, "That name is taken."); need(len(pin) >= 6, "PIN needs at least 6 characters.")
                        need(d.get("role") in ("client",) + CARRIERS and d.get("city") in C and 9 <= len(phone) <= 15, "Check your role, town and WhatsApp number.")
                        uid = account(T, name, pin, d["role"], d["city"], phone)
                    else:
                        if len(FAILS) > 10000: FAILS.clear()
                        count, since = FAILS.get(name.lower(), (0, 0))
                        need(count < 5 or time.time()-since > 300, "Too many attempts. Wait 5 minutes.")
                        if not (u and secrets.compare_digest(u["hash"], digest(pin, u["salt"]))):
                            FAILS[name.lower()] = (count+1 if time.time()-since < 300 else 1, time.time()); raise Bad("Name or PIN is wrong.")
                        need(not u.get("off"), "This account is suspended.")
                        FAILS.pop(name.lower(), None); uid = u["id"]
                    new_session = secrets.token_urlsafe(32)
                elif a == "logout": SESSIONS.pop(self.sid(), None); cookie = ""
                else:
                    uid = SESSIONS.get(self.sid()); need(uid, "Please log in again.")
                    who = get(T, "users", uid); need(not who.get("off"), "This account is suspended.")
                    error = act(T, who, a, d)
                store(T); S = T
                if new_session: SESSIONS[new_session] = uid; cookie = new_session
            self.reply(400 if error else 200, {"error": error}, cookie=cookie)
        except Bad as e: self.reply(400, {"error": str(e)})
        except sqlite3.Error: self.reply(500, {"error": "Storage error, please try again."})
        except (KeyError, ValueError, TypeError): self.reply(400, {"error": "Bad request."})

PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>LoadLink: cargo and truck matching</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<style>
body{margin:0;font:15px/1.5 system-ui,sans-serif;background:#eef1f0;color:#14231f}
header{background:#0f3d33;color:#fff;padding:10px max(16px,calc(50% - 450px));display:flex;gap:10px;align-items:center;flex-wrap:wrap;border-bottom:5px solid #f2b705}
header b{font-size:20px;margin-right:auto}main{max-width:900px;margin:auto;padding:12px}
section,.c{background:#fff;border:1px solid #cfd8d5;border-radius:6px;padding:12px;margin-bottom:12px}
h2{font-size:17px;margin:0 0 8px}input,select,button{font:inherit;padding:7px;margin:3px 0;border:1px solid #9aaba6;border-radius:4px;max-width:100%}
button{background:#0f3d33;color:#fff;cursor:pointer}button.a{background:#f2b705;color:#14231f}
#map{height:320px;margin-bottom:12px;border-radius:6px}.m{background:#eef1f0;padding:4px 8px;margin:3px 0;border-radius:4px}small{color:#52655f}
</style></head><body>
<header><b>LoadLink: cargo and truck matching</b><span id="who"></span></header><main><div id="map"></div><div id="app"></div></main>
<script>
const C={Harare:[-17.829,31.053],Bulawayo:[-20.15,28.583],Mutare:[-18.97,32.67],Gweru:[-19.45,29.817],Masvingo:[-20.074,30.833],Kwekwe:[-18.928,29.815],Beitbridge:[-22.217,30],Chiredzi:[-21.05,31.667],Chinhoyi:[-17.367,30.2],"Victoria Falls":[-17.933,25.833],Johannesburg:[-26.204,28.047],Lusaka:[-15.387,28.323],Beira:[-19.833,34.85]};
let D={users:[],loads:[],offers:[]},me=null,sel=null,last='';
const $=i=>document.getElementById(i),v=i=>$(i).value.trim();
const esc=s=>String(s).replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');
const U=id=>D.users.find(u=>u.id==id),L=id=>D.loads.find(l=>l.id==id),O=id=>D.offers.find(o=>o.id==id);
const roles={client:'Client',driver:'Truck owner',company:'Transport company',admin:'Super admin'};
const opts=s=>Object.keys(C).map(c=>`<option ${c==s?'selected':''}>${c}</option>`).join('');
function km(a,b){const r=Math.PI/180,x=(b[1]-a[1])*r*Math.cos((a[0]+b[0])*r/2),y=(b[0]-a[0])*r;return Math.hypot(x,y)*6371}
const TYPES={Flatbed:1,Enclosed:1.1,Refrigerated:1.3,Tanker:1.25};
// USD placeholders: base 50 + tonne-km rate by truck type + hazard 20% + tolls per 30 t trip
const price=(k,t,l={})=>Math.round(50+k*t*0.1*(TYPES[l.type]||1)*(l.haz?1.2:1)+k*0.05*Math.ceil(t/30));
const abroad=l=>['Johannesburg','Lusaka','Beira'].some(c=>c==l.from||c==l.to);
const stars=id=>U(id).stars?` ★${U(id).stars}`:'';
let home=false;
const filled=l=>l.filled;
const map=L_init();let layer=L_layer();
function L_init(){const m=window.L.map('map').setView([-19,30],6);window.L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{attribution:'© OpenStreetMap contributors'}).addTo(m);return m}
function L_layer(){return window.L.layerGroup().addTo(map)}
async function road(a,b){
 try{const r=await fetch(`https://router.project-osrm.org/route/v1/driving/${a[1]},${a[0]};${b[1]},${b[0]}?overview=full&geometries=geojson`);const j=(await r.json()).routes[0];
 return{k:Math.round(j.distance/1000),line:j.geometry.coordinates.map(p=>[p[1],p[0]]),est:false}}
 catch(e){return{k:Math.round(km(a,b)*1.3),line:[a,b],est:true}}
}
async function show(id){
 sel=id;const l=L(id),r=await road(C[l.from],C[l.to]);if(sel!=id)return;layer.clearLayers();
 window.L.polyline(r.line,{color:'#0f3d33',weight:5}).addTo(layer);
 [['Pickup: '+l.from,C[l.from]],['Drop: '+l.to,C[l.to]]].forEach(p=>window.L.circleMarker(p[1],{color:'#f2b705',radius:8}).bindTooltip(p[0]).addTo(layer));
 D.offers.filter(o=>o.load==id&&o.pos).forEach(o=>window.L.marker(o.pos).bindTooltip('🚚 '+esc(U(o.by).name),{permanent:true}).addTo(layer));
 map.fitBounds(r.line,{padding:[30,30]});
}

function auth(){
 $('who').innerHTML='';
 $('app').innerHTML=`<section><h2>Log in</h2><input id="ln" placeholder="Name"> <input id="lp" type="password" placeholder="PIN"> <button onclick="login()">Log in</button></section>
<section><h2>Register</h2><select id="rr"><option value="client">Client</option><option value="driver">Truck owner / driver</option><option value="company">Transport company</option></select>
<input id="rn" placeholder="Name or company name"> <input id="rp" type="password" placeholder="Choose a PIN"> <input id="rh" placeholder="WhatsApp, e.g. 263771234567"> <label>Based in <select id="rc">${opts('Masvingo')}</select></label> <button class="a" onclick="reg()">Register</button></section>`;
}
async function api(a,b){const r=await fetch('/api/'+a,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});const j=await r.json();if(!r.ok)alert(j.error);await load(true);return r.ok}
async function load(force){const t=await (await fetch('/api/state')).text();if(!force&&(t==last||document.activeElement.matches('input,select')))return;last=t;const j=JSON.parse(t);me=j.me;if(me)D=j;render()}
const login=()=>api('login',{name:v('ln'),pin:v('lp')});
const reg=()=>api('register',{name:v('rn'),pin:v('rp'),phone:v('rh'),role:v('rr'),city:v('rc')});
async function post(){if(await api('post',{from:v('pf'),to:v('pt'),t:v('pw'),goods:v('pg'),type:v('py'),haz:$('ph').checked})){const l=D.loads.at(-1);if(l)show(l.id)}}
const bid=id=>api('bid',{id,t:v('t'+id),price:v('p'+id)});
const counter=id=>api('counter',{id,price:v('c'+id)});
const accept=id=>api('accept',{id,price:O(id).price});
const reject=id=>api('reject',{id}),pay=id=>api('pay',{id}),loaded=id=>api('loaded',{id}),verify=id=>api('verify',{id});
const send=id=>v('s'+id)&&api('send',{id,x:v('s'+id)});
const deliver=id=>api('deliver',{id,code:v('d'+id)});
function dispute(id){const x=prompt('What went wrong? (late, damaged, missing)');if(x)api('dispute',{id,x})}
const settle=(id,st)=>api('settle',{id,st}),rate=(id,n)=>api('rate',{id,n});
function photo(id,f){if(!f)return;const i=new Image();i.onload=()=>{const c=document.createElement('canvas');c.width=400;c.height=400*i.height/i.width;c.getContext('2d').drawImage(i,0,0,c.width,c.height);api('photo',{id,photo:c.toDataURL('image/jpeg',.6)})};i.src=URL.createObjectURL(f)}
function locate(id){navigator.geolocation?navigator.geolocation.getCurrentPosition(async g=>{if(await api('locate',{id,lat:g.coords.latitude,lon:g.coords.longitude}))show(O(id).load)},()=>alert('Allow location access. Phones need HTTPS.')):alert('This browser has no GPS.')}
const addTruck=()=>api('truck',{reg:v('vr'),cap:v('vc'),lic:v('vl'),ins:v('vi'),fit:v('vf')});
const truckLine=t=>`<div class="m">${esc(t.reg)}, ${t.cap} t, licence ${esc(t.lic)}, insurance to ${t.ins}, fitness to ${t.fit}</div>`;
function offer(o){
 const l=L(o.load),c=U(o.by),cl=U(l.by),mine=me.id==o.by||me.id==l.by,myTurn=mine&&o.st=='open'&&((me.id==l.by)==(o.turn=='client'));
 const contact=u=>`${esc(u.name)}: ${esc(u.phone)} <a href="https://wa.me/${u.phone}" target="_blank" rel="noopener">Open WhatsApp</a>`;
 let h=`<div class="c"><b>${esc(c.name)}</b>${stars(c.id)} (${roles[c.role]}${c.ok?', verified':', not verified'}) offers ${o.t} t for <b>$${o.price}</b>. Status: ${o.st}`;
 h+=o.msgs.map(m=>`<div class="m">${esc(U(m.by).name)}: ${esc(m.x)}</div>`).join('');
 if(myTurn)h+=`<div><button class="a" onclick="accept(${o.id})">Accept $${o.price}</button> <input id="c${o.id}" type="number" placeholder="New price"> <button onclick="counter(${o.id})">Counter</button> <button onclick="reject(${o.id})">Reject</button></div>`;
 else if(mine&&o.st=='open')h+=`<div><small>Waiting for the other side to reply to your price.</small></div>`;
 if(mine&&o.st!='rejected')h+=`<div><input id="s${o.id}" placeholder="Message"> <button onclick="send(${o.id})">Send</button></div>`;
 if(o.st!='open'&&o.st!='rejected'&&(mine||me.role=='admin'))h+=`<div>${contact(cl)}<br>${contact(c)}</div>`;
 if(o.st=='accepted'&&me.id==l.by)h+=`<button class="a" onclick="pay(${o.id})">Pay $${o.price} into escrow (simulated)</button>`;
 const live=o.st=='held'||o.st=='loaded';
 if(live&&me.id==l.by)h+=`<div>Delivery code for your receiver: <b>${o.code}</b></div>`;
 if(o.st=='held'&&me.id==l.by)h+=`<button onclick="loaded(${o.id})">Goods are loaded</button>`;
 if(live&&me.id==o.by)h+=`<div><button onclick="locate(${o.id})">Share my location</button> <label>Proof photo <input type="file" accept="image/*" onchange="photo(${o.id},this.files[0])"></label> <input id="d${o.id}" placeholder="Delivery code"> <button onclick="deliver(${o.id})">Confirm delivery</button></div>`;
 if(live&&mine)h+=`<button onclick="dispute(${o.id})">Raise a dispute</button>`;
 if(o.photo&&(mine||me.role=='admin'))h+=`<div><img src="${o.photo}" alt="Delivery proof" width="200"></div>`;
 if(o.st=='disputed')h+=me.role=='admin'?`<button onclick="settle(${o.id},'released')">Pay carrier</button> <button onclick="settle(${o.id},'refunded')">Refund client</button>`:'<div>Funds are frozen until the admin decides.</div>';
 if(o.st=='released')h+=`<div>Delivered. Carrier total $${(o.price*.93).toFixed(2)}, platform fee $${(o.price*.07).toFixed(2)}.</div>`;
 if(['released','refunded'].includes(o.st)&&mine&&!(o.rate||{})[me.id])h+=`<div>Rate the other side: ${[1,2,3,4,5].map(n=>`<button onclick="rate(${o.id},${n})">${n}★</button>`).join(' ')}</div>`;
 if(o.st=='accepted'&&mine)h+=`<div><a target="_blank" rel="noopener" href="https://wa.me/${me.id==l.by?c.phone:cl.phone}?text=${encodeURIComponent(`LoadLink: offer accepted, ${l.from} to ${l.to}, ${o.t} t, $${o.price}`)}">Send WhatsApp alert</a></div>`;
 return h+'</div>';
}
function card(l){
 const left=l.t-filled(l),carrier=me.role=='driver'||me.role=='company';
 const offs=D.offers.filter(o=>o.load==l.id&&(me.role=='admin'||me.id==l.by||me.id==o.by));
 let h=`<section><h2>${l.from} to ${l.to}: ${esc(l.goods)}</h2>${l.t} t, ${l.km} km${l.est?' (estimate)':''}, guide price <b>$${l.price}</b>. ${left} t still open. ${l.type||'Flatbed'}${l.haz?', hazardous':''}. Client: ${esc(U(l.by).name)}${stars(l.by)} <button onclick="show(${l.id})">Show on map</button>`;
 if(carrier&&left>0&&!offs.some(o=>o.st=='open'))h+=me.ok?`<div>Tonnes <input id="t${l.id}" type="number" value="${Math.min(left,30)}"> Your price $<input id="p${l.id}" type="number" value="${price(l.km,Math.min(left,30),l)}"> <button class="a" onclick="bid(${l.id})">Send offer</button></div>`:`<div class="m">Bidding opens once an admin verifies your account.</div>`;
 if(abroad(l))h+='<div class="m">Cross-border: check passports, permits, customs declaration, commercial invoice and transit insurance.</div>';
 return h+offs.map(offer).join('')+'</section>';
}
let near='';
function render(){
 if(!me)return auth();
 $('who').innerHTML=`${esc(me.name)}, ${roles[me.role]} <button onclick="load(true)">Refresh</button> <button class="a" onclick="api('logout')">Log out</button>`;
 let h='',ls=[...D.loads];
 if(me.role=='client'){ls=ls.filter(l=>l.by==me.id);h=`<section><h2>Post a load</h2><label>From <select id="pf">${opts(me.city)}</select></label> <label>To <select id="pt">${opts('Harare')}</select></label> <input id="pg" placeholder="Goods, e.g. maize"> <input id="pw" type="number" placeholder="Weight in tonnes"> <select id="py">${Object.keys(TYPES).map(x=>`<option>${x}</option>`).join('')}</select> <label><input id="ph" type="checkbox"> Hazardous</label> <button class="a" onclick="post()">Calculate price and post</button></section>`}
 else if(me.role=='admin'){h=`<section><h2>Users (${D.users.length})</h2>${D.users.map(u=>`<div class="m">${esc(u.name)}, ${roles[u.role]}, ${u.city} ${esc(u.phone)} ${u.ok?'verified':`<button onclick="verify(${u.id})">Verify</button>`}${(u.fleet||[]).map(truckLine).join('')}</div>`).join('')}</section><p>${D.loads.length} loads, ${D.offers.length} bids, ${D.offers.filter(o=>o.st=='disputed').length} disputes, platform fees $${(D.offers.filter(o=>o.st=='released').reduce((a,o)=>a+o.price*.07,0)).toFixed(2)}</p>`}
 else{const at=C[near||me.city];ls=ls.filter(l=>filled(l)<l.t||D.offers.some(o=>o.load==l.id&&o.by==me.id)).sort((a,b)=>km(at,C[a.from])-km(at,C[b.from]));
  if(home)ls=ls.filter(l=>km(C[l.to],C[me.city])<km(C[l.from],C[me.city]));
  h=(me.ok?'':'<section><div class="m">Your account is pending verification by an admin. You can add trucks now; bidding opens once verified.</div></section>')+
   `<section><label>Loads nearest to <select onchange="near=this.value;render()">${opts(near||me.city)}</select></label> <label><input type="checkbox" ${home?'checked':''} onchange="home=this.checked;render()"> Return loads towards ${me.city}</label></section>
  <section><h2>My fleet</h2>${(me.fleet||[]).map(truckLine).join('')}<input id="vr" placeholder="Registration"> <input id="vc" type="number" placeholder="Capacity (t)"> <input id="vl" placeholder="Driver licence no."> <label>Insurance expiry <input id="vi" type="date"></label> <label>Fitness expiry <input id="vf" type="date"></label> <button onclick="addTruck()">Add truck</button></section>`}
 $('app').innerHTML=h+(ls.map(card).join('')||'<section>No loads yet.</section>');
}
let tab='home',q='';
const render0=render,card0=card;
post=async function(){if(await api('post',{from:v('pf'),to:v('pt'),t:v('pw'),goods:v('pg'),type:v('py'),haz:$('ph').checked,date:v('pd'),info:v('pi')})){const l=D.loads.at(-1);if(l)show(l.id)}};
card=function(l){let x=`<div><small>${l.date?'Pickup date: '+l.date+'. ':''}${esc(l.info||'')}${l.cancelled?' <b>CANCELLED</b>':''}</small></div>`;
 if(!l.cancelled&&!l.filled&&(me.id==l.by||me.role=='admin'))x+=`<button onclick="confirm('Cancel this load?')&&api('cancel',{id:${l.id}})">Cancel load</button>`;
 return card0(l).replace('</h2>','</h2>'+x)};
const deals=()=>D.offers.filter(o=>!['open','rejected'].includes(o.st));
function csv(){const rows=[['Load','From','To','Tonnes','Price USD','Status'],...deals().map(o=>{const l=L(o.load);return[l.id,l.from,l.to,o.t,o.price,o.st]})];
 const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([rows.map(r=>r.join(',')).join('\n')],{type:'text/csv'}));a.download='loadlink-deals.csv';a.click()}
function allLoads(){layer.clearLayers();D.loads.filter(l=>!l.cancelled&&l.filled<l.t).forEach(l=>window.L.circleMarker(C[l.from],{color:'#0f3d33',radius:9}).bindTooltip(`${l.from} to ${l.to}, ${l.t} t`).on('click',()=>show(l.id)).addTo(layer));sel=null;map.setView([-20,30],6)}
function filter(x){q=x.toLowerCase();document.querySelectorAll('#app section[data-load]').forEach(e=>e.hidden=!e.textContent.toLowerCase().includes(q))}
render=function(){render0();if(!me)return;
 const unread=(D.notes||[]).filter(n=>!n.read).length,d=deals(),sum=a=>a.reduce((x,o)=>x+o.price,0).toFixed(0);
 const nav=`<section>${[['home','Loads'],['deals','My deals'],['alerts',`Alerts (${unread})`],['profile','Profile']].map(([k,n])=>`<button class="${tab==k?'a':''}" onclick="tab='${k}';render()">${n}</button>`).join(' ')} <button onclick="allLoads()">All open loads on map</button>
 <div>Loads: <b>${D.loads.length}</b> · Offers: <b>${D.offers.length}</b> · Deals: <b>${d.length}</b> · Deal value: <b>$${sum(d)}</b> · In escrow: <b>$${sum(d.filter(o=>['held','loaded','disputed'].includes(o.st)))}</b></div></section>`;
 let body=$('app').innerHTML;
 if(tab=='deals')body=`<section><button onclick="csv()">Download CSV</button></section>`+(d.map(o=>{const l=L(o.load);return`<section><h2>${l.from} to ${l.to}: ${esc(l.goods)}</h2>${offer(o)}</section>`}).join('')||'<section>No deals yet.</section>');
 if(tab=='alerts')body=`<section><button onclick="api('read')">Mark all read</button>${(D.notes||[]).map(n=>`<div class="m">${n.read?'':'● '}${n.at}: ${esc(n.x)}</div>`).join('')||'<p>No alerts yet.</p>'}</section>`;
 if(tab=='profile')body=`<section><h2>Change PIN</h2><input id="po" type="password" placeholder="Current PIN"> <input id="pn" type="password" placeholder="New PIN"> <button onclick="api('pin',{old:v('po'),new:v('pn')})">Change</button></section>`;
 $('app').innerHTML=nav+(tab=='home'?`<input placeholder="Search place or goods" value="${esc(q)}" oninput="filter(this.value)">`:'')+body;
 if(tab=='home'){const ls=$('app').querySelectorAll('section');ls.forEach(e=>{if(e.querySelector('h2')&&e.textContent.includes('guide price'))e.dataset.load=1});filter(q);
  if($('pg'))$('pg').insertAdjacentHTML('afterend',' <label>Pickup date <input id="pd" type="date"></label> <input id="pi" placeholder="Notes for drivers">');
  if(me.role=='admin')D.users.filter(u=>u.id!=me.id).forEach(u=>{const row=[...document.querySelectorAll('.m')].find(e=>e.textContent.startsWith(u.name+','));if(row)row.insertAdjacentHTML('beforeend',` <button onclick="api('suspend',{id:${u.id}})">${u.off?'Restore':'Suspend'}</button>`)})}
};
load(true);setInterval(load,4000);
</script></body></html>
'''

if __name__ == "__main__":
    S = init()
    port = int(os.environ.get("PORT", 8000))
    print(f"LoadLink running on http://localhost:{port}", flush=True)
    ThreadingHTTPServer((os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"), port), H).serve_forever()
