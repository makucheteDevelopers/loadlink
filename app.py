#!/usr/bin/env python3
"""LoadLink: freight matching across Southern Africa and beyond.
Run: python3 loadlink.py (then open http://localhost:8000)
No third-party Python packages. Browser needs Leaflet CDN, OSM tiles and OSRM routing."""
import base64, copy, hashlib, json, math, os, re, secrets, sqlite3, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

C = {
    "Harare": (-17.829, 31.053), "Bulawayo": (-20.15, 28.583), "Mutare": (-18.97, 32.67),
    "Gweru": (-19.45, 29.817), "Masvingo": (-20.074, 30.833), "Kwekwe": (-18.928, 29.815),
    "Beitbridge": (-22.217, 30.0), "Chiredzi": (-21.05, 31.667), "Chinhoyi": (-17.367, 30.2),
    "Victoria Falls": (-17.933, 25.833), "Gaborone": (-24.628, 25.923), "Francistown": (-21.167, 27.5),
    "Johannesburg": (-26.204, 28.047), "Pretoria": (-25.747, 28.188), "Durban": (-29.858, 31.021),
    "Cape Town": (-33.925, 18.424), "Lusaka": (-15.387, 28.323), "Ndola": (-12.969, 28.637),
    "Kitwe": (-12.802, 28.213), "Lubumbashi": (-11.66, 27.48), "Blantyre": (-15.786, 35.006),
    "Lilongwe": (-13.962, 33.774), "Beira": (-19.833, 34.85), "Maputo": (-25.969, 32.573),
    "Nacala": (-14.542, 40.672), "Nampula": (-15.116, 39.266), "Tete": (-16.156, 33.587),
    "Quelimane": (-17.878, 36.888), "Windhoek": (-22.56, 17.083), "Walvis Bay": (-22.958, 14.505),
    "Dar es Salaam": (-6.792, 39.208), "Nairobi": (-1.292, 36.822), "Lobito": (-12.364, 13.536),
}
COUNTRY = {
    "Harare": "Zimbabwe", "Bulawayo": "Zimbabwe", "Mutare": "Zimbabwe", "Gweru": "Zimbabwe",
    "Masvingo": "Zimbabwe", "Kwekwe": "Zimbabwe", "Beitbridge": "Zimbabwe", "Chiredzi": "Zimbabwe",
    "Chinhoyi": "Zimbabwe", "Victoria Falls": "Zimbabwe", "Gaborone": "Botswana",
    "Francistown": "Botswana", "Johannesburg": "South Africa", "Pretoria": "South Africa",
    "Durban": "South Africa", "Cape Town": "South Africa", "Lusaka": "Zambia", "Ndola": "Zambia",
    "Kitwe": "Zambia", "Lubumbashi": "DR Congo", "Blantyre": "Malawi", "Lilongwe": "Malawi",
    "Beira": "Mozambique", "Maputo": "Mozambique", "Nacala": "Mozambique", "Nampula": "Mozambique",
    "Tete": "Mozambique", "Quelimane": "Mozambique", "Windhoek": "Namibia", "Walvis Bay": "Namibia",
    "Dar es Salaam": "Tanzania", "Nairobi": "Kenya", "Lobito": "Angola",
}
TYPES = {"Flatbed": 1, "Enclosed": 1.1, "Refrigerated": 1.3, "Tanker": 1.25}
CATEGORIES = ("Agriculture", "Mining", "Fuel", "Construction", "Consumer goods", "Machinery", "Other")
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
    need(lo <= x <= hi, "Number is out of range.")
    return x

def intnum(x, lo, hi):
    try: x = float(x)
    except (TypeError, ValueError): raise Bad("Enter a whole number.")
    need(x == int(x), "Enter a whole number.")
    x = int(x)
    need(lo <= x <= hi, "Number is out of range.")
    return x

def text(x, n=200):
    x = str(x or "").strip()
    need(0 < len(x) <= n, "A field is empty or too long.")
    return x

def digest(pin, salt):
    return hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 200_000).hex()

def account(S, name, pin, role, city, phone):
    salt = secrets.token_hex(16)
    S["n"] += 1
    S["users"].append(dict(id=S["n"], name=name, salt=salt, hash=digest(pin, salt), role=role,
                           city=city, phone=phone, ok=role == "admin", fleet=[]))
    return S["n"]

def store(S):
    with DB:
        DB.execute("REPLACE INTO kv VALUES(1,?)", (json.dumps(S),))

def init():
    DB.execute("CREATE TABLE IF NOT EXISTS kv(id INTEGER PRIMARY KEY, data TEXT)")
    row = DB.execute("SELECT data FROM kv").fetchone()
    if row:
        S = json.loads(row[0])
        S.setdefault("notes", [])
        changed = False
        for u in S.get("users", []):
            for t in u.get("fleet", []):
                if "id" not in t:
                    S["n"] += 1
                    t["id"] = S["n"]
                    changed = True
        if changed:
            store(S)
        return S
    S = dict(n=0, users=[], loads=[], offers=[], notes=[])
    pw = os.environ.get("ADMIN_PASSWORD") or secrets.token_urlsafe(9)
    account(S, "Super Admin", pw, "admin", "Harare", "")
    store(S)
    print(f"\n  First run. Admin name: Super Admin   password: {pw}   (write it down)\n", flush=True)
    return S

def get(S, table, i):
    for x in S[table]:
        if x["id"] == i:
            return x
    raise Bad("Record not found.")

def filled(S, lid):
    return sum(o["t"] for o in S["offers"] if o["load"] == lid and o["st"] not in DEAD)

def note(S, uid, msg):
    S.setdefault("notes", []).append(dict(to=uid, x=msg, at=time.strftime("%d %b %H:%M"), read=False))
    S["notes"] = S["notes"][-2000:]

def log(o, st, uid, msg=""):
    o.setdefault("events", []).append(dict(st=st, by=uid, at=time.strftime("%d %b %H:%M"), note=msg))

def road(a, b):
    try:
        u = f"https://router.project-osrm.org/route/v1/driving/{a[1]},{a[0]};{b[1]},{b[0]}?overview=false"
        with urllib.request.urlopen(u, timeout=6) as r:
            return round(json.load(r)["routes"][0]["distance"] / 1000), False
    except Exception:
        x = math.radians(b[1] - a[1]) * math.cos(math.radians((a[0] + b[0]) / 2))
        y = math.radians(b[0] - a[0])
        return round(math.hypot(x, y) * 6371 * 1.3), True

def view(S, me):
    """Only send each person what they are allowed to see."""
    admin = me["role"] == "admin"
    loads = {l["id"]: l for l in S["loads"]}
    offers = [dict(o) for o in S["offers"]
              if o["load"] in loads and (admin or me["id"] in (o["by"], loads[o["load"]]["by"]))]
    seen = {l["id"] for l in S["loads"]
            if admin or l["by"] == me["id"] or
            (me["role"] in CARRIERS and not l.get("cancelled") and filled(S, l["id"]) < l["t"])} | {o["load"] for o in offers}
    seen_ids = {me["id"]} | {loads[i]["by"] for i in seen}
    phone_ids = {me["id"]}
    for o in offers:
        client = loads[o["load"]]["by"]
        seen_ids.add(o["by"])
        if o["st"] not in ("open", "rejected"):
            phone_ids |= {o["by"], client}
        if me["id"] != client and not admin:
            o.pop("code", None)
    out = [dict(l, filled=filled(S, l["id"])) for l in S["loads"] if l["id"] in seen]
    users = []
    for u in S["users"]:
        if not admin and u["id"] not in seen_ids:
            continue
        ratings = [n for o in S["offers"] for by, n in o.get("rate", {}).items()
                   if int(by) != u["id"] and u["id"] in (o["by"], loads[o["load"]]["by"])]
        d = {k: u[k] for k in ("id", "name", "role", "ok", "city")}
        d["stars"] = f"{sum(ratings) / len(ratings):.1f}" if ratings else ""
        if admin or u["id"] == me["id"]:
            d["fleet"] = u["fleet"]
        if admin or u["id"] in phone_ids:
            d["phone"] = u["phone"]
        if admin:
            d["off"] = u.get("off", False)
        users.append(d)
    return dict(me=next(u for u in users if u["id"] == me["id"]), users=users, loads=out,
                offers=offers, notes=[n for n in S.get("notes", []) if n["to"] == me["id"]][::-1][:50])

def act(S, me, a, d):
    role, uid = me["role"], me["id"]

    def new(table, **kw):
        S["n"] += 1
        item = dict(id=S["n"], **kw)
        S[table].append(item)
        return item

    if a == "post":
        need(role == "client")
        f, t, w, ty = d["from"], d["to"], num(d["t"], .1, 100000), d["type"]
        goods = str(d.get("goods") or "").strip()
        need(goods, "Describe the goods.")
        haz = d.get("haz") is True
        cat = d.get("cat") or "Other"
        need(cat in CATEGORIES, "Choose a cargo category.")
        need(f in C and t in C and f != t and ty in TYPES, "Pick two different places and a truck type.")
        k, est = d["road"]
        price = round(50 + k * w * .1 * TYPES[ty] * (1.2 if haz else 1) + k * .05 * math.ceil(w / 30))
        new("loads", by=uid, **{"from": f}, to=t, t=w, goods=text(goods), cat=cat, km=k, est=est,
            type=ty, haz=haz, price=price,
            date=str(d.get("date") or "") if re.fullmatch(r"\d{4}-\d\d-\d\d", str(d.get("date"))) else "",
            info=str(d.get("info") or "")[:300])
        for u in S["users"]:
            if u["role"] in CARRIERS and u["ok"]:
                note(S, u["id"], f"New load: {f} to {t}, {w:g} t")
    elif a == "bid":
        need(role in CARRIERS and me["ok"], "Your account is still being verified by an admin.")
        l = get(S, "loads", d["id"])
        need(not l.get("cancelled"), "This load was cancelled.")
        left = l["t"] - filled(S, l["id"])
        need(left > 0, "This load is already full.")
        t, p = num(d["t"], .1, left), num(d["price"], 1, 1e8)
        need(not any(o["load"] == l["id"] and o["by"] == uid and o["st"] == "open" for o in S["offers"]),
             "You already have an open offer.")
        o = new("offers", load=l["id"], by=uid, t=t, price=p, turn="client", st="open", msgs=[], events=[])
        log(o, "open", uid)
        note(S, l["by"], f"{me['name']} offered ${p:g} for {t:g} t")
    elif a == "truck":
        need(role in CARRIERS)
        need(all(re.fullmatch(r"\d{4}-\d\d-\d\d", str(d[k])) for k in ("ins", "fit")), "Enter both expiry dates.")
        S["n"] += 1
        me["fleet"].append(dict(id=S["n"], reg=text(d["reg"], 20), cap=num(d["cap"], .5, 100),
                                lic=text(d["lic"], 30), ins=d["ins"], fit=d["fit"]))
    elif a == "del_truck":
        need(role in CARRIERS)
        me["fleet"] = [t for t in me["fleet"] if str(t.get("id")) != str(d.get("id"))]
    elif a == "verify":
        need(role == "admin")
        get(S, "users", d["id"])["ok"] = True
        note(S, d["id"], "Your account is verified.")
    elif a == "suspend":
        need(role == "admin" and d["id"] != uid)
        u = get(S, "users", d["id"])
        u["off"] = not u.get("off", False)
    elif a == "profile":
        phone = re.sub(r"\D", "", str(d.get("phone", "")))
        need(9 <= len(phone) <= 15, "Enter a valid WhatsApp number.")
        need(d.get("city") in C, "Choose a city.")
        me["phone"], me["city"] = phone, d["city"]
    elif a == "pin":
        need(secrets.compare_digest(me["hash"], digest(text(d["old"], 100), me["salt"])), "Current PIN is wrong.")
        new_pin = text(d["new"], 100)
        need(len(new_pin) >= 6, "PIN needs at least 6 characters.")
        me["salt"] = secrets.token_hex(16)
        me["hash"] = digest(new_pin, me["salt"])
    elif a == "read":
        for n in S.get("notes", []):
            if n["to"] == uid:
                n["read"] = True
    elif a == "cancel":
        l = get(S, "loads", d["id"])
        need(uid == l["by"] or role == "admin")
        need(not l.get("cancelled") and filled(S, l["id"]) == 0,
             "A load with accepted offers cannot be cancelled.")
        l["cancelled"] = True
        for o in S["offers"]:
            if o["load"] == l["id"] and o["st"] == "open":
                o["st"] = "rejected"
                log(o, "rejected", uid, "Load cancelled")
                note(S, o["by"], "A load you bid on was cancelled.")
    else:
        o = get(S, "offers", d["id"])
        l = get(S, "loads", o["load"])
        client, carrier, st = uid == l["by"], uid == o["by"], o["st"]
        party = client or carrier
        turn = st == "open" and (client if o["turn"] == "client" else carrier)
        live = st in ("held", "loaded")

        def say(x):
            o["msgs"].append(dict(by=uid, x=x))

        if a == "counter":
            need(turn)
            o["price"] = num(d["price"], 1, 1e8)
            say(f"Counter offer: ${o['price']:g}")
            o["turn"] = "carrier" if client else "client"
            log(o, "open", uid, f"Counter ${o['price']:g}")
        elif a == "accept":
            need(turn)
            need(o["t"] <= l["t"] - filled(S, l["id"]), "Not enough weight left on this load.")
            need(d.get("price") == o["price"], "The price changed. Check it and accept again.")
            o["st"] = "accepted"
            log(o, "accepted", uid)
        elif a == "reject":
            need(turn)
            o["st"] = "rejected"
            log(o, "rejected", uid)
        elif a == "send":
            need(party and st != "rejected")
            x = text(d["x"], 500)
            if st == "open":
                x = re.sub(r"\+?\d(?:[\s\-.()]*\d){6,}", "[number hidden until accepted]", x)
            say(x)
        elif a == "pay":
            need(client and st == "accepted")
            o.update(st="held", code=f"{secrets.randbelow(10**6):06d}", tries=0)
            log(o, "held", uid)
        elif a == "loaded":
            need(client and st == "held")
            o["st"] = "loaded"
            log(o, "loaded", uid)
        elif a == "deliver":
            need(carrier and live)
            need(o["tries"] < 5, "Too many wrong codes. Raise a dispute.")
            if str(d["code"]) == o["code"]:
                o["st"] = "released"
                log(o, "released", uid)
            else:
                o["tries"] += 1
                return "That code does not match."
        elif a == "dispute":
            need(party and live)
            say("Dispute: " + text(d["x"]))
            o["st"] = "disputed"
            log(o, "disputed", uid)
        elif a == "settle":
            need(role == "admin" and st == "disputed" and d["st"] in ("released", "refunded"))
            o["st"] = d["st"]
            log(o, d["st"], uid)
        elif a == "rate":
            need(party and st in ("released", "refunded") and str(uid) not in o.get("rate", {}))
            o.setdefault("rate", {})[str(uid)] = intnum(d["n"], 1, 5)
        elif a == "locate":
            need(carrier and live)
            o["pos"] = [num(d["lat"], -90, 90), num(d["lon"], -180, 180)]
        elif a == "photo":
            need(carrier and live)
            p = str(d["photo"])
            need(len(p) < 200_000 and re.fullmatch(r"data:image/jpeg;base64,[A-Za-z0-9+/=]+", p),
                 "Photo is too large or invalid.")
            o["photo"] = p
        else:
            raise Bad("Unknown action.")
        if a in ("counter", "accept", "reject", "send", "pay", "loaded", "deliver", "dispute", "settle"):
            for x in {l["by"], o["by"]} - {uid}:
                note(S, x, f"{l['from']} to {l['to']}: {'new message' if a == 'send' else o['st']}")

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def reply(self, code, body, kind="application/json", cookie=None):
        body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        if cookie is not None:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            self.send_header("Set-Cookie", f"sid={cookie}; HttpOnly; SameSite=Strict; Path=/{secure}")
        self.end_headers()
        self.wfile.write(body)

    def sid(self):
        m = re.search(r"sid=([\w-]+)", self.headers.get("Cookie", ""))
        return m.group(1) if m else ""

    def do_GET(self):
        if self.path == "/":
            return self.reply(200, PAGE, "text/html; charset=utf-8")
        if self.path != "/api/state":
            return self.reply(404, {"error": "Not found"})
        with LOCK:
            uid = SESSIONS.get(self.sid())
            if not uid:
                return self.reply(200, {"me": None})
            try:
                u = get(S, "users", uid)
                if u.get("off"):
                    SESSIONS.pop(self.sid(), None)
                    return self.reply(200, {"me": None})
            except Bad:
                SESSIONS.pop(self.sid(), None)
                return self.reply(200, {"me": None})
            self.reply(200, view(S, u))

    def do_POST(self):
        global S
        try:
            n = int(self.headers.get("Content-Length", 0))
            need(0 <= n < 300_000 and self.headers.get("Content-Type", "").startswith("application/json"), "Bad request.")
            d = json.loads(self.rfile.read(n) or b"{}")
            a = self.path.removeprefix("/api/")
            if a == "post":
                need(d.get("from") in C and d.get("to") in C, "Unknown place.")
                d["road"] = road(C[d["from"]], C[d["to"]])
            with LOCK:
                T = copy.deepcopy(S)
                cookie = error = new_session = None
                uid = None
                if a in ("login", "register"):
                    name, pin = text(d.get("name"), 60), text(d.get("pin"), 100)
                    u = next((u for u in T["users"] if u["name"].lower() == name.lower()), None)
                    if a == "register":
                        phone = re.sub(r"\D", "", str(d.get("phone", "")))
                        need(not u, "That name is taken.")
                        need(len(pin) >= 6, "PIN needs at least 6 characters.")
                        need(d.get("role") in ("client",) + CARRIERS and d.get("city") in C and 9 <= len(phone) <= 15,
                             "Check your role, town and WhatsApp number.")
                        uid = account(T, name, pin, d["role"], d["city"], phone)
                    else:
                        if len(FAILS) > 10000:
                            FAILS.clear()
                        count, since = FAILS.get(name.lower(), (0, 0))
                        need(count < 5 or time.time() - since > 300, "Too many attempts. Wait 5 minutes.")
                        if not (u and secrets.compare_digest(u["hash"], digest(pin, u["salt"]))):
                            FAILS[name.lower()] = (count + 1 if time.time() - since < 300 else 1, time.time())
                            raise Bad("Name or PIN is wrong.")
                        need(not u.get("off"), "This account is suspended.")
                        FAILS.pop(name.lower(), None)
                        uid = u["id"]
                    new_session = secrets.token_urlsafe(32)
                elif a == "logout":
                    SESSIONS.pop(self.sid(), None)
                    cookie = ""
                else:
                    uid = SESSIONS.get(self.sid())
                    need(uid, "Please log in again.")
                    who = get(T, "users", uid)
                    need(not who.get("off"), "This account is suspended.")
                    error = act(T, who, a, d)
                store(T)
                S = T
                if new_session:
                    SESSIONS[new_session] = uid
                    cookie = new_session
            self.reply(400 if error else 200, {"error": error}, cookie=cookie)
        except Bad as e:
            self.reply(400, {"error": str(e)})
        except sqlite3.Error:
            self.reply(500, {"error": "Storage error, please try again."})
        except (KeyError, ValueError, TypeError):
            self.reply(400, {"error": "Bad request."})
        except Exception:
            self.reply(500, {"error": "Unexpected server error."})

PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>LoadLink: cargo and truck matching</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<style>
:root{--bg:#f1f5f4;--panel:#fff;--ink:#0f1f1c;--muted:#64748b;--brand:#0f5132;--brand2:#0b3d27;--accent:#f2b705;--danger:#dc2626;--ok:#15803d;--border:#e2e8f0;--radius:12px;--shadow:0 1px 2px rgba(15,23,42,.06),0 4px 12px rgba(15,23,42,.04)}
*{box-sizing:border-box}
body{margin:0;font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;background:var(--bg);color:var(--ink)}
[hidden]{display:none!important}
button,input,select,textarea{font:inherit}
a{color:var(--brand)}
.shell{display:flex;min-height:100vh}
.sidebar{width:232px;flex:0 0 232px;position:sticky;top:0;height:100vh;padding:16px;display:flex;flex-direction:column;gap:14px;background:linear-gradient(180deg,#0b2f25,#08231c);color:#d7ebe4}
.brand{font-size:20px;font-weight:800;color:#fff;letter-spacing:-.02em;line-height:1.1}
.brand small{display:block;font-size:11px;font-weight:500;color:#9fc3b7;margin-top:3px;letter-spacing:.02em}
.nav{display:flex;flex-direction:column;gap:4px}
.nav-item{display:flex;align-items:center;gap:8px;width:100%;text-align:left;background:transparent;border:0;color:#d7ebe4;padding:9px 10px;border-radius:8px;cursor:pointer;font-size:13px;font-weight:500}
.nav-item:hover{background:rgba(255,255,255,.07)}
.nav-item.active{background:var(--accent);color:#14231f;font-weight:700}
.nav-ico{width:18px;display:inline-flex;justify-content:center}
.side-foot{margin-top:auto}
.user-card{display:flex;gap:10px;align-items:center;background:rgba(255,255,255,.06);padding:10px;border-radius:10px}
.avatar{width:34px;height:34px;flex:0 0 34px;border-radius:50%;background:var(--accent);color:#14231f;display:grid;place-items:center;font-weight:800}
.user-name{font-size:13px;font-weight:700;color:#fff;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:130px}
.user-role{font-size:11px;color:#9fc3b7}
.ok{color:#4ade80}.warn{color:#fbbf24}
.main{flex:1;min-width:0}
.topbar{position:sticky;top:0;z-index:600;background:rgba(255,255,255,.94);backdrop-filter:blur(8px);border-bottom:1px solid var(--border);padding:10px 20px;display:flex;justify-content:space-between;align-items:center;gap:12px}
.top-title{font-size:16px;font-weight:700}
.top-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.content{padding:18px 20px 40px}
.workspace{display:grid;grid-template-columns:minmax(0,1fr) 380px;gap:16px;align-items:start;max-width:1400px;margin:0 auto}
.card{background:var(--panel);border:1px solid var(--border);border-radius:var(--radius);padding:16px;box-shadow:var(--shadow);margin-bottom:14px}
.section-head{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:8px}
h2{font-size:17px;margin:0 0 8px}
h3{font-size:15px;margin:0 0 8px}
h4{font-size:14px;margin:0 0 8px}
.muted{color:var(--muted)}.small{font-size:12px}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:16px}
.kpi{padding:14px;margin:0}
.kpi-label{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);font-weight:700}
.kpi-value{font-size:23px;font-weight:800;margin-top:4px;line-height:1.2}
.kpi-sub{font-size:11px;color:var(--muted);margin-top:2px}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:8px 12px;border-radius:8px;border:1px solid transparent;background:#e2e8f0;color:#0f1f1c;cursor:pointer;font-weight:650;font-size:13px;text-decoration:none}
.btn:hover{filter:brightness(.97)}
.btn.primary{background:var(--brand);color:#fff}
.btn.accent{background:var(--accent);color:#14231f}
.btn.ghost{background:transparent;border-color:#cbd5e1;color:#0f1f1c}
.btn.danger-ghost{background:transparent;border-color:#fecaca;color:#b91c1c}
.btn.sm{padding:5px 9px;font-size:12px;border-radius:7px}
.pill{display:inline-flex;align-items:center;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;border:1px solid transparent;background:#e2e8f0;color:#334155;white-space:nowrap}
.pill.open{background:#dbeafe;color:#1d4ed8}.pill.partial{background:#fef3c7;color:#92400e}
.pill.full{background:#ede9fe;color:#5b21b6}.pill.transit{background:#ccfbf1;color:#0f766e}
.pill.cancelled,.pill.rejected,.pill.disputed{background:#fee2e2;color:#b91c1c}
.pill.released,.pill.ok{background:#dcfce7;color:#166534}
.pill.accepted,.pill.held,.pill.loaded{background:#e0e7ff;color:#3730a3}
.pill.refunded,.pill.pending{background:#e2e8f0;color:#475569}
.pill.hazard{background:#ffedd5;color:#9a3412}.pill.intl{background:#e0f2fe;color:#0369a1}
.pill.cat{background:#f1f5f9;color:#475569}
input,select,textarea{padding:8px 10px;border:1px solid #cbd5e1;border-radius:8px;background:#fff;color:var(--ink);width:100%;max-width:100%}
input:focus,select:focus,textarea:focus{outline:2px solid rgba(15,81,50,.18);border-color:var(--brand)}
label{font-size:12px;color:var(--muted);display:flex;flex-direction:column;gap:4px}
.form-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px 12px}
.form-actions{display:flex;gap:8px;align-items:center;margin-top:12px;flex-wrap:wrap}
.check{flex-direction:row;align-items:center;gap:8px;color:var(--ink);font-size:13px}
.check input{width:auto}
.est-box{background:#f8fafc;border:1px dashed #cbd5e1;border-radius:10px;padding:10px 12px;margin-top:12px;font-size:13px}
.notice{background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:9px 11px;font-size:13px;margin:8px 0}
.notice.warn{background:#fffbeb;border-color:#fde68a;color:#92400e}
.notice.ok{background:#f0fdf4;border-color:#bbf7d0;color:#166534}
.note{background:#f8fafc;border:1px solid #e2e8f0;padding:8px 10px;border-radius:8px;font-size:13px;margin:8px 0}
.empty{padding:24px;text-align:center;color:var(--muted)}
.load-head{display:flex;justify-content:space-between;gap:12px;align-items:flex-start}
.load-head h3{margin:0;font-size:17px}
.badges{display:flex;gap:6px;flex-wrap:wrap;justify-content:flex-end}
.load-meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px;margin:12px 0;padding:10px 0;border-top:1px solid #eef2f1;border-bottom:1px solid #eef2f1}
.load-meta div,.detail-grid div,.profile-grid div{display:flex;flex-direction:column;font-size:12px}
.load-meta b,.detail-grid b,.profile-grid b{font-size:15px}
.load-foot{display:flex;justify-content:space-between;gap:10px;align-items:center;flex-wrap:wrap}
.actions{display:flex;gap:8px;flex-wrap:wrap}
.detail-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:12px 0}
.profile-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin:10px 0}
.filter-bar{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px;align-items:end}
.row-item{display:flex;justify-content:space-between;gap:10px;padding:9px 0;border-bottom:1px solid #eef2f1;cursor:pointer}
.row-item:hover{background:#f8fafc}
.dash-grid{display:grid;grid-template-columns:1.3fr .7fr;gap:14px}
.offer-card{border:1px solid #e2e8f0;border-radius:10px;padding:12px;margin-top:12px;background:#fcfdfd}
.offer-head{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;align-items:center}
.offer-price{font-size:18px;font-weight:800;display:flex;gap:8px;align-items:center}
.offer-actions{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin:8px 0}
.offer-actions input{width:auto;min-width:100px;max-width:150px}
.msgs{display:flex;flex-direction:column;gap:4px;margin:8px 0;max-height:180px;overflow:auto}
.msg{background:#fff;border:1px solid #e2e8f0;padding:5px 8px;border-radius:8px;font-size:13px}
.msg.me{background:#e8f5ef;border-color:#b7dfce;align-self:flex-end}
.msg-form{display:flex;gap:6px;margin:8px 0}
.contacts{display:flex;flex-direction:column;gap:4px;font-size:13px;margin:8px 0}
.code-box{background:#fff7db;border:1px solid var(--accent);padding:8px 10px;border-radius:8px;margin:8px 0}
.code-box b{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:18px;letter-spacing:.08em}
.carrier-tools{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:8px 0}
.carrier-tools input{width:auto;min-width:120px}
.file-btn{font-size:12px;color:var(--muted);display:inline-flex;flex-direction:row;align-items:center;gap:6px;border:1px solid #cbd5e1;border-radius:7px;padding:5px 9px;cursor:pointer;background:#fff}
.file-btn input{display:none}
.timeline{margin-top:8px;border-top:1px dashed #e2e8f0;padding-top:6px}
.event{font-size:12px;color:var(--muted)}
.event span{color:#94a3b8;margin-right:6px}
.proof img{max-width:100%;border-radius:8px;border:1px solid #e2e8f0;margin-top:8px}
.rate-row{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:8px 0}
.map-card{position:sticky;top:76px;align-self:start;padding:12px;background:#fff;border:1px solid var(--border);border-radius:var(--radius);box-shadow:var(--shadow)}
.map-head{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px}
.map-head .muted{font-size:12px;flex:1;text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#map{height:420px;border-radius:10px}
.map-foot{font-size:11px;color:var(--muted);display:flex;gap:12px;margin-top:8px;align-items:center}
.legend-dot{width:9px;height:9px;border-radius:50%;display:inline-block;margin-right:4px;background:#14b8a6}
.legend-dot.route{background:#0f766e}
.map-fallback{padding:20px;color:var(--muted)}
.modal-backdrop{position:fixed;inset:0;background:rgba(15,23,42,.55);display:flex;align-items:flex-start;justify-content:center;padding:24px;z-index:1000;overflow:auto}
.modal{background:#fff;border-radius:14px;width:min(820px,100%);box-shadow:0 20px 50px rgba(0,0,0,.3)}
.modal-head{display:flex;justify-content:space-between;gap:12px;padding:16px 18px;border-bottom:1px solid var(--border);position:sticky;top:0;background:#fff;border-radius:14px 14px 0 0;z-index:2}
.modal-body{padding:18px}
.icon-btn{background:transparent;border:0;font-size:20px;cursor:pointer;color:#64748b}
.section-title{margin-top:18px}
#toasts{position:fixed;right:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;z-index:2000}
.toast{background:#0f1f1c;color:#fff;padding:10px 14px;border-radius:10px;box-shadow:var(--shadow);font-size:13px;max-width:320px}
.toast.ok{background:#15803d}.toast.err{background:#b91c1c}
.auth-wrap{min-height:100vh;display:grid;grid-template-columns:1.1fr .9fr;background:#0b2f25;color:#fff}
.auth-left{padding:40px 48px;display:flex;flex-direction:column;justify-content:center}
.auth-left .brand{font-size:28px}
.auth-left h1{font-size:32px;line-height:1.15;margin:16px 0 10px;letter-spacing:-.02em}
.auth-left p{color:#b7d6cb;max-width:540px;font-size:15px}
.auth-points{list-style:none;padding:0;margin:16px 0;display:grid;gap:8px;color:#d7ebe4;font-size:14px}
.auth-points li::before{content:"✓";color:var(--accent);font-weight:800;margin-right:8px}
.auth-stats{display:flex;gap:20px;flex-wrap:wrap;margin-top:20px;color:#9fc3b7;font-size:12px}
.auth-stats b{display:block;color:#fff;font-size:20px}
.auth-right{background:#f8fafc;color:var(--ink);display:flex;align-items:center;justify-content:center;padding:24px}
.auth-card{width:min(460px,100%);background:#fff;border:1px solid var(--border);border-radius:16px;padding:24px;box-shadow:var(--shadow)}
.seg{display:flex;background:#eef2f1;padding:4px;border-radius:10px;margin-bottom:16px}
.seg button{flex:1;border:0;background:transparent;padding:8px;border-radius:8px;cursor:pointer;color:#475569;font-weight:600}
.seg button.active{background:#fff;color:#0f1f1c;box-shadow:0 1px 2px rgba(0,0,0,.08)}
.auth-card input,.auth-card select{margin-top:2px}
.auth-card .form-grid{margin-top:10px}
.user-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.user-card2{border:1px solid #e2e8f0;border-radius:10px;padding:12px;background:#fcfdfd}
.truck-row{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid #eef2f1;align-items:center}
.note-row{display:flex;justify-content:space-between;gap:10px;padding:8px 0;border-bottom:1px solid #eef2f1}
.note-row.unread{font-weight:700}

/* Animated Hero Truck Styles */
.hero-scene{position:relative;margin:22px 0 18px;border-radius:16px;overflow:hidden;background:linear-gradient(180deg,#08231c 0%,#0f3d33 58%,#143d34 100%);border:1px solid rgba(255,255,255,.12);box-shadow:0 18px 40px rgba(0,0,0,.35);min-height:190px}
.hero-sky-glow{position:absolute;right:-40px;top:-50px;width:240px;height:240px;border-radius:50%;background:radial-gradient(circle,rgba(242,183,5,.28),transparent 68%);pointer-events:none}
.hero-pins{position:absolute;top:14px;left:16px;right:16px;display:flex;justify-content:space-between;pointer-events:none;z-index:3}
.hero-pin{font-size:10px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;background:rgba(8,35,28,.72);border:1px solid rgba(242,183,5,.45);color:#f8e3a1;padding:3px 8px;border-radius:999px}
.hero-road-wrap{position:absolute;left:0;right:0;bottom:0;height:74px;overflow:hidden}
.hero-road{position:absolute;left:0;right:0;bottom:0;height:44px;background:linear-gradient(180deg,#1f2d2a,#111a18)}
.hero-road-line{position:absolute;left:-120px;right:-120px;bottom:19px;height:4px;background:repeating-linear-gradient(90deg,#f2b705 0 34px,transparent 34px 68px);animation:roadMove 1.1s linear infinite;opacity:.9}
@keyframes roadMove{0%{transform:translateX(0)}100%{transform:translateX(-68px)}}
.hero-truck-stage{position:absolute;left:50%;bottom:22px;transform:translateX(-50%);width:min(460px,92%);z-index:2}
.hero-truck-svg{width:100%;height:auto;display:block;filter:drop-shadow(0 10px 14px rgba(0,0,0,.4))}
.truck-bounce{animation:truckBob .55s ease-in-out infinite}
@keyframes truckBob{0%,100%{transform:translateY(0)}50%{transform:translateY(-2.5px)}}
.wheel-spin{transform-box:fill-box;transform-origin:center;animation:wheelSpin .6s linear infinite}
@keyframes wheelSpin{100%{transform:rotate(360deg)}}
.speed-line{animation:speedDash .75s linear infinite;opacity:.75}
.speed-line.s2{animation-delay:.22s}.speed-line.s3{animation-delay:.42s}
@keyframes speedDash{0%{transform:translateX(18px);opacity:0}30%{opacity:.85}100%{transform:translateX(-32px);opacity:0}}
.exhaust-puff{animation:puff .9s ease-out infinite;opacity:0}
.exhaust-puff.p2{animation-delay:.3s}.exhaust-puff.p3{animation-delay:.6s}
@keyframes puff{0%{transform:translate(0,0) scale(.6);opacity:.7}100%{transform:translate(-24px,-14px) scale(1.8);opacity:0}}
.hero-beacon{animation:beacon 1s ease-in-out infinite}
@keyframes beacon{0%,100%{opacity:1}50%{opacity:.25}}

/* Dashboard Opening Hero Banner */
.dash-hero{position:relative;overflow:hidden;border-radius:14px;margin-bottom:16px;padding:18px 20px;background:linear-gradient(120deg,#0b2f25 0%,#0f5132 65%,#0d402a 100%);color:#fff;box-shadow:var(--shadow);display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}
.dash-hero-text{position:relative;z-index:2;max-width:560px}
.dash-hero-text h2{margin:0 0 4px;font-size:19px;color:#fff}
.dash-hero-text p{margin:0;color:#bfe0d5;font-size:13px}
.dash-hero-badges{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.hero-badge{font-size:11px;font-weight:700;background:rgba(255,255,255,.12);border:1px solid rgba(255,255,255,.2);color:#e7f6f0;padding:3px 9px;border-radius:999px}
.hero-badge.amber{background:var(--accent);color:#14231f;border-color:transparent}
.dash-hero-track{position:relative;z-index:2;width:260px;height:86px;flex:0 0 auto;background:rgba(0,0,0,.22);border:1px solid rgba(255,255,255,.14);border-radius:12px;overflow:hidden;padding:6px 10px}
.dash-hero-track .mini-road{position:absolute;left:0;right:0;bottom:16px;height:3px;background:repeating-linear-gradient(90deg,rgba(242,183,5,.9) 0 20px,transparent 20px 40px);animation:roadMove 1s linear infinite}
.mini-truck-wrap{position:absolute;left:12px;right:12px;top:10px;animation:miniTruckCruise 3.2s ease-in-out infinite alternate}
@keyframes miniTruckCruise{0%{transform:translateX(-8px)}100%{transform:translateX(34px)}}

@media (max-width:1100px){
 .workspace{grid-template-columns:1fr}
 .map-card{position:static;order:2}
 #map{height:300px}
 .dash-grid{grid-template-columns:1fr}
}
@media (max-width:820px){
 .shell{flex-direction:column}
 .sidebar{width:100%;height:auto;position:static;flex-direction:row;flex-wrap:wrap;align-items:center;gap:8px;padding:10px}
 .nav{flex-direction:row;overflow-x:auto;gap:4px;flex:1;min-width:0}
 .nav-item{width:auto;white-space:nowrap;padding:7px 9px}
 .side-foot{display:none}
 .topbar{padding:10px 12px}
 .content{padding:12px}
 .auth-wrap{grid-template-columns:1fr}
 .auth-left{padding:26px 20px}
 .auth-left h1{font-size:25px}
 .modal-backdrop{padding:10px}
 .dash-hero-track{width:100%}
}
</style></head><body>
<div id="auth" class="auth-wrap"></div>
<div id="shell" class="shell" hidden>
  <aside class="sidebar">
    <div class="brand">LoadLink<small>Freight network · SADC</small></div>
    <nav id="nav" class="nav"></nav>
    <div class="side-foot" id="sideFoot"></div>
  </aside>
  <div class="main">
    <header class="topbar">
      <div class="top-title" id="topTitle">Dashboard</div>
      <div class="top-actions">
        <span class="pill ok">Live</span>
        <button class="btn ghost sm" onclick="load(true)">Refresh</button>
        <button class="btn ghost sm" onclick="logout()">Log out</button>
      </div>
    </header>
    <div class="content">
      <div class="workspace">
        <div id="view"></div>
        <aside class="map-card">
          <div class="map-head"><b>Route map</b><span id="mapInfo" class="muted"></span><button class="btn ghost sm" onclick="showAllLoads()">All open</button></div>
          <div id="map"></div>
          <div class="map-foot"><span><span class="legend-dot"></span> pickup</span><span><span class="legend-dot route"></span> selected route</span><span>© OpenStreetMap</span></div>
        </aside>
      </div>
    </div>
  </div>
</div>
<div id="toasts"></div>
<div id="modalRoot"></div>
<script>
const C=/*CITIES*/{};const COUNTRY=/*COUNTRY*/{};const TYPES=/*TYPES*/{};const CATS=/*CATS*/[];
let D={users:[],loads:[],offers:[],notes:[]},me=null,last="",view="dashboard",authMode="login";
let map=null,layer=null,selected=null,filters={q:"",from:"",to:"",cat:"",sort:""};
const routeCache={};
const $=i=>document.getElementById(i);
const v=i=>{const e=$(i);return e?String(e.value||"").trim():"";};
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>"&#"+c.charCodeAt(0)+";");
const U=id=>D.users.find(u=>u.id==id);
const L=id=>D.loads.find(l=>l.id==id);
const O=id=>D.offers.find(o=>o.id==id);
const roles={client:"Client",driver:"Truck owner",company:"Transport company",admin:"Super admin"};
const stLabel={open:"Open",rejected:"Rejected",accepted:"Accepted",held:"In escrow",loaded:"Loaded",disputed:"Disputed",released:"Released",refunded:"Refunded"};
function carrierRole(r){return r==="driver"||r==="company";}
function money(n){return "$"+Number(n||0).toLocaleString("en-US",{maximumFractionDigits:0});}
function moneyExact(n){return "$"+Number(n||0).toFixed(2);}
function uname(id){const u=U(id);return u?u.name:"User";}
function stars(id){const u=U(id);return u&&u.stars?" ★"+u.stars:"";}
function pill(st,label){return `<span class="pill ${esc(st)}">${esc(label||st)}</span>`;}
function country(c){return COUNTRY[c]||"";}
function km(a,b){const r=Math.PI/180,x=(b[1]-a[1])*r*Math.cos((a[0]+b[0])*r/2),y=(b[0]-a[0])*r;return Math.hypot(x,y)*6371;}
function cityOptions(sel){
 const groups={};
 Object.keys(C).sort((a,b)=>(country(a)||"").localeCompare(country(b)||"")||a.localeCompare(b)).forEach(c=>{
  const co=country(c)||"Other"; if(!groups[co])groups[co]=[]; groups[co].push(c);
 });
 return Object.entries(groups).map(([co,cs])=>`<optgroup label="${esc(co)}">${cs.map(c=>`<option ${c===sel?"selected":""}>${esc(c)}</option>`).join("")}</optgroup>`).join("");
}
function guidePrice(k,t,l){const T=TYPES[l.type]||1,haz=l.haz?1.2:1;return Math.round(50+k*t*0.1*T*haz+k*0.05*Math.ceil((t||0)/30));}
function loadStatus(l){
 if(l.cancelled)return ["cancelled","Cancelled"];
 if(D.offers.some(o=>o.load===l.id&&["held","loaded","disputed"].includes(o.st)))return ["transit","In transit"];
 const f=l.filled||0;
 if(f>=l.t)return ["full","Fully booked"];
 if(f>0)return ["partial","Partially filled"];
 return ["open","Open"];
}
function deals(){return D.offers.filter(o=>!["open","rejected"].includes(o.st));}
function setAuth(m){authMode=m;renderAuth();}
function setFilter(k,val){filters[k]=val;renderLoadsList();}
function toast(msg,type){
 const t=document.createElement("div");t.className="toast "+(type||"");t.textContent=msg;$("toasts").appendChild(t);
 setTimeout(()=>{t.remove();},4000);
}
async function api(a,b){
 try{
  const r=await fetch("/api/"+a,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b||{})});
  let j={};try{j=await r.json();}catch(e){}
  if(!r.ok)toast((j&&j.error)||"Request failed","err");
  await load(true);
  return r.ok;
 }catch(e){toast("Network error. Check your connection.","err");return false;}
}
async function load(force){
 if(!force&&document.hidden)return;
 try{
  const res=await fetch("/api/state");
  const t=await res.text();
  if(!force&&(t===last||document.activeElement.matches("input,select,textarea")))return;
  last=t;
  const j=JSON.parse(t);
  me=j.me;
  if(me)D={users:j.users||[],loads:j.loads||[],offers:j.offers||[],notes:j.notes||[]};
  else D={users:[],loads:[],offers:[],notes:[]};
  render();
 }catch(e){toast("Connection problem. Retrying…","err");}
}

/* Animated SVG Hero Truck Markup */
function heroTruckSVG(){return `<svg viewBox="0 0 460 150" class="hero-truck-svg" role="img" aria-label="LoadLink freight truck in motion">
 <defs>
  <linearGradient id="cabGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#15803d"/><stop offset="100%" stop-color="#0b3d27"/></linearGradient>
  <linearGradient id="trailerGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#ffffff"/><stop offset="100%" stop-color="#dbe7e2"/></linearGradient>
  <linearGradient id="roadGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#22332f"/><stop offset="100%" stop-color="#101917"/></linearGradient>
 </defs>
 <!-- speed lines -->
 <g stroke="#f2b705" stroke-width="3" stroke-linecap="round">
  <line class="speed-line" x1="28" y1="52" x2="70" y2="52"/>
  <line class="speed-line s2" x1="18" y1="72" x2="64" y2="72"/>
  <line class="speed-line s3" x1="34" y1="92" x2="76" y2="92"/>
 </g>
 <!-- exhaust puffs -->
 <g fill="#cbd5e1">
  <circle class="exhaust-puff" cx="346" cy="96" r="5"/>
  <circle class="exhaust-puff p2" cx="342" cy="88" r="6"/>
  <circle class="exhaust-puff p3" cx="336" cy="80" r="7"/>
 </g>
 <g class="truck-bounce">
  <!-- trailer -->
  <rect x="78" y="36" width="252" height="82" rx="10" fill="url(#trailerGrad)" stroke="#94a3b8" stroke-width="2"/>
  <rect x="90" y="48" width="228" height="26" rx="4" fill="#0f5132"/>
  <text x="204" y="66" text-anchor="middle" font-family="system-ui,sans-serif" font-weight="800" font-size="14" fill="#ffffff" letter-spacing="1.5">LOADLINK</text>
  <rect x="90" y="82" width="92" height="24" rx="4" fill="#e2e8f0"/>
  <rect x="190" y="82" width="62" height="24" rx="4" fill="#fef3c7" stroke="#f2b705"/>
  <text x="221" y="98" text-anchor="middle" font-family="system-ui,sans-serif" font-weight="800" font-size="10" fill="#92400e">SADC</text>
  <rect x="260" y="82" width="58" height="24" rx="4" fill="#e2e8f0"/>
  <!-- chassis -->
  <rect x="72" y="114" width="264" height="10" rx="4" fill="#1e293b"/>
  <!-- cab -->
  <path d="M334 118 L334 52 Q334 42 344 42 L382 42 Q396 42 404 56 L424 88 L430 92 Q434 96 434 104 L434 118 Z" fill="url(#cabGrad)" stroke="#083021" stroke-width="2"/>
  <!-- amber stripe -->
  <rect x="336" y="96" width="94" height="7" rx="2" fill="#f2b705"/>
  <!-- windshield -->
  <path d="M372 48 L392 48 Q400 48 405 57 L415 78 L372 78 Z" fill="#bae6fd" stroke="#0f5132" stroke-width="1.5"/>
  <!-- headlight -->
  <rect x="419" y="99" width="12" height="8" rx="2" fill="#fff7cc" stroke="#f2b705"/>
  <!-- roof beacon -->
  <rect class="hero-beacon" x="388" y="33" width="16" height="7" rx="3" fill="#f2b705"/>
 </g>
 <!-- wheels -->
 <g>
  <g transform="translate(132,124)"><circle r="19" fill="#0f172a" stroke="#475569" stroke-width="3"/>
   <g class="wheel-spin"><circle r="9" fill="#94a3b8"/><line x1="-9" y1="0" x2="9" y2="0" stroke="#334155" stroke-width="2.5"/><line x1="0" y1="-9" x2="0" y2="9" stroke="#334155" stroke-width="2.5"/></g></g>
  <g transform="translate(206,124)"><circle r="19" fill="#0f172a" stroke="#475569" stroke-width="3"/>
   <g class="wheel-spin"><circle r="9" fill="#94a3b8"/><line x1="-9" y1="0" x2="9" y2="0" stroke="#334155" stroke-width="2.5"/><line x1="0" y1="-9" x2="0" y2="9" stroke="#334155" stroke-width="2.5"/></g></g>
  <g transform="translate(368,124)"><circle r="19" fill="#0f172a" stroke="#475569" stroke-width="3"/>
   <g class="wheel-spin"><circle r="9" fill="#94a3b8"/><line x1="-9" y1="0" x2="9" y2="0" stroke="#334155" stroke-width="2.5"/><line x1="0" y1="-9" x2="0" y2="9" stroke="#334155" stroke-width="2.5"/></g></g>
 </g>
</svg>`;}

function miniTruckSVG(){return `<svg viewBox="0 0 220 56" style="width:100%;height:52px;display:block">
 <rect x="14" y="10" width="108" height="30" rx="5" fill="#f8fafc" stroke="#94a3b8" stroke-width="1.5"/>
 <rect x="24" y="17" width="88" height="10" rx="2" fill="#0f5132"/>
 <text x="68" y="25" text-anchor="middle" font-family="system-ui,sans-serif" font-weight="800" font-size="7" fill="#fff" letter-spacing="1">LOADLINK</text>
 <path d="M126 40 L126 15 Q126 11 130 11 L148 11 Q155 11 159 18 L169 33 L174 36 L174 40 Z" fill="#15803d"/>
 <rect x="129" y="31" width="43" height="4" rx="1.5" fill="#f2b705"/>
 <path d="M143 14 L151 14 Q155 14 157 19 L162 29 L143 29 Z" fill="#bae6fd"/>
 <g transform="translate(42,42)"><circle r="8" fill="#0f172a" stroke="#64748b" stroke-width="2"/><circle class="wheel-spin" r="3" fill="#cbd5e1"/></g>
 <g transform="translate(92,42)"><circle r="8" fill="#0f172a" stroke="#64748b" stroke-width="2"/><circle class="wheel-spin" r="3" fill="#cbd5e1"/></g>
 <g transform="translate(148,42)"><circle r="8" fill="#0f172a" stroke="#64748b" stroke-width="2"/><circle class="wheel-spin" r="3" fill="#cbd5e1"/></g>
</svg>`;}

function render(){
 if(!me){
  $("shell").hidden=true;$("auth").hidden=false;selected=null;view="dashboard";
  $("modalRoot").innerHTML="";renderAuth();return;
 }
 $("auth").hidden=true;$("shell").hidden=false;renderApp();
}
function renderAuth(){
 const cities=Object.keys(C).length;
 $("auth").innerHTML=`<div class="auth-left">
  <div class="brand">LoadLink<small>Freight network · SADC</small></div>
  <div class="hero-scene">
   <div class="hero-sky-glow"></div>
   <div class="hero-pins"><span class="hero-pin">Harare</span><span class="hero-pin">Beira</span><span class="hero-pin">Joburg</span></div>
   <div class="hero-truck-stage">${heroTruckSVG()}</div>
   <div class="hero-road-wrap"><div class="hero-road"></div><div class="hero-road-line"></div></div>
  </div>
  <h1>Move cargo across the region with trusted carriers.</h1>
  <p>Post a load, compare verified transport companies, negotiate in one place and track delivery from pickup to release.</p>
  <ul class="auth-points"><li>Verified transport companies and drivers</li><li>Escrow-style payment flow with delivery codes</li><li>Live route pricing and map tracking</li><li>WhatsApp contact after an offer is accepted</li></ul>
  <div class="auth-stats"><div><b>${cities}</b>cities & corridors</div><div><b>${Object.keys(COUNTRY).length}</b>countries</div><div><b>3</b>account types</div></div>
 </div>
 <div class="auth-right"><div class="auth-card">
  <div class="seg"><button class="${authMode==="login"?"active":""}" onclick="setAuth('login')">Log in</button><button class="${authMode==="register"?"active":""}" onclick="setAuth('register')">Register</button></div>
  ${authMode==="login"?`
   <h2>Welcome back</h2>
   <div class="form-grid"><label>Name<input id="ln" placeholder="Your registered name" onkeydown="if(event.key==='Enter')login()"></label><label>PIN<input id="lp" type="password" placeholder="PIN" onkeydown="if(event.key==='Enter')login()"></label></div>
   <div class="form-actions"><button class="btn primary" onclick="login()">Log in</button></div>
   <p class="muted small" style="margin-top:12px">Admin login uses the name <b>Super Admin</b> and the password shown in server logs on first run.</p>
  `:`
   <h2>Create an account</h2>
   <div class="form-grid">
    <label>Role<select id="rr"><option value="client">Client</option><option value="driver">Truck owner / driver</option><option value="company">Transport company</option></select></label>
    <label>Name or company<input id="rn" placeholder="Name or company name"></label>
    <label>PIN<input id="rp" type="password" placeholder="At least 6 characters"></label>
    <label>WhatsApp<input id="rh" placeholder="e.g. 263771234567"></label>
    <label>Based in<select id="rc">${cityOptions("Harare")}</select></label>
   </div>
   <div class="form-actions"><button class="btn accent" onclick="registerUser()">Register</button></div>
   <p class="muted small" style="margin-top:12px">Carrier accounts need admin verification before bidding. Clients can post immediately.</p>
  `}
 </div></div>`;
}
async function login(){
 const ok=await api("login",{name:v("ln"),pin:v("lp")});
 if(ok)toast("Welcome back","ok");
}
async function registerUser(){
 const ok=await api("register",{name:v("rn"),pin:v("rp"),phone:v("rh"),role:v("rr"),city:v("rc")});
 if(ok)toast("Account created","ok");
}
async function logout(){
 const ok=await api("logout");
 if(ok)toast("Logged out");
}
function navItems(){
 const unread=(D.notes||[]).filter(n=>!n.read).length;
 const items=[["dashboard","Dashboard","▦"]];
 if(me.role==="client"){items.push(["post","Post load","＋"],["loads","My loads","▤"]);}
 else if(carrierRole(me.role)){items.push(["loads","Find loads","⌕"],["fleet","My fleet","🚛"]);}
 else {items.push(["loads","All loads","▤"],["users","Users","👥"],["disputes","Disputes","⚠"]);}
 items.push(["deals","Deals","📦"],["alerts",`Alerts${unread?" ("+unread+")":""}`,"🔔"],["profile","Profile","⚙"]);
 return items;
}
function go(k){view=k;selected=null;$("modalRoot").innerHTML="";renderApp();window.scrollTo(0,0);}
function renderApp(){
 const items=navItems();
 $("nav").innerHTML=items.map(([k,label,icon])=>`<button class="nav-item ${view===k?"active":""}" onclick="go('${k}')"><span class="nav-ico">${icon}</span><span>${label}</span></button>`).join("");
 $("sideFoot").innerHTML=`<div class="user-card"><div class="avatar">${esc((me.name||"?").slice(0,1).toUpperCase())}</div><div><div class="user-name">${esc(me.name)}</div><div class="user-role">${roles[me.role]} ${me.ok?'· <span class="ok">Verified</span>':'· <span class="warn">Pending</span>'}</div></div></div>`;
 const titles={dashboard:"Dashboard",post:"Post a load",loads:me.role==="client"?"My loads":me.role==="admin"?"All loads":"Find loads",deals:"Deals",fleet:"My fleet",alerts:"Alerts",profile:"Profile",users:"Users",disputes:"Disputes"};
 $("topTitle").textContent=titles[view]||"LoadLink";
 renderView();
 ensureMap();
 if(selected&&L(selected))drawLoad(L(selected));
 else if(view==="dashboard"||view==="loads")showAllLoads();
 if(selected)renderModal();
}
function renderView(){
 const el=$("view");
 if(view==="dashboard")el.innerHTML=dashboardHTML();
 else if(view==="post")el.innerHTML=postHTML();
 else if(view==="loads"){el.innerHTML=loadsShellHTML();renderLoadsList();}
 else if(view==="deals")el.innerHTML=dealsHTML();
 else if(view==="fleet")el.innerHTML=fleetHTML();
 else if(view==="alerts")el.innerHTML=alertsHTML();
 else if(view==="profile")el.innerHTML=profileHTML();
 else if(view==="users")el.innerHTML=usersHTML();
 else if(view==="disputes")el.innerHTML=disputesHTML();
 else el.innerHTML=dashboardHTML();
 if(view==="post")updateEstimate();
}
function kpi(label,value,sub){return `<div class="card kpi"><div class="kpi-label">${esc(label)}</div><div class="kpi-value">${value}</div>${sub?`<div class="kpi-sub">${esc(sub)}</div>`:""}</div>`;}
function miniLoadRow(l){
 const [sk,sl]=loadStatus(l);
 return `<div class="row-item" onclick="openLoad(${l.id})"><div><b>${esc(l.from)} → ${esc(l.to)}</b><div class="muted small">${esc(l.goods)} · ${l.t} t · ${l.km} km</div></div><div>${pill(sk,sl)}</div></div>`;
}
function dashboardHeroHTML(){
 const openCount=D.loads.filter(l=>!l.cancelled&&(l.filled||0)<l.t).length;
 return `<div class="dash-hero">
  <div class="dash-hero-text">
   <h2>Regional freight in motion</h2>
   <p>Live corridor matching across Zimbabwe, South Africa, Mozambique, Zambia and the wider SADC region.</p>
   <div class="dash-hero-badges">
    <span class="hero-badge amber">${openCount} open load${openCount===1?"":"s"}</span>
    <span class="hero-badge">Verified carriers</span>
    <span class="hero-badge">Escrow delivery codes</span>
   </div>
  </div>
  <div class="dash-hero-track">
   <div class="mini-truck-wrap">${miniTruckSVG()}</div>
   <div class="mini-road"></div>
  </div>
 </div>`;
}
function dashboardHTML(){
 const d=deals();
 const sum=a=>a.reduce((s,o)=>s+Number(o.price||0),0);
 const released=d.filter(o=>o.st==="released");
 const escrow=d.filter(o=>["held","loaded","disputed"].includes(o.st));
 let kpis="";
 if(me.role==="client"){
  const myLoads=D.loads.filter(l=>l.by===me.id);
  const active=myLoads.filter(l=>!l.cancelled&&(l.filled||0)<l.t);
  const review=D.offers.filter(o=>o.st==="open"&&o.turn==="client");
  kpis=kpi("Active loads",active.length,myLoads.length+" total")+
       kpi("Offers to review",review.length,D.offers.filter(o=>o.st==="open").length+" open")+
       kpi("Active deals",d.filter(o=>["accepted","held","loaded"].includes(o.st)).length)+
       kpi("In escrow",money(sum(escrow)),"held safely");
 } else if(carrierRole(me.role)){
  const avail=D.loads.filter(l=>!l.cancelled&&(l.filled||0)<l.t&&!D.offers.some(o=>o.load===l.id&&o.by===me.id&&o.st==="open"));
  const openBids=D.offers.filter(o=>o.st==="open");
  const jobs=d.filter(o=>["accepted","held","loaded"].includes(o.st));
  kpis=kpi("Loads available",avail.length,"near "+me.city)+
       kpi("Open offers",openBids.length)+
       kpi("Active jobs",jobs.length)+
       kpi("Released earnings",money(sum(released)*0.93),"after 7% fee");
 } else {
  const disp=D.offers.filter(o=>o.st==="disputed").length;
  kpis=kpi("Users",D.users.length)+kpi("Loads",D.loads.length)+
       kpi("Offers",D.offers.length)+kpi("Disputes",disp,disp?"Needs action":"")+
       kpi("Platform fees",money(sum(released)*0.07));
 }
 let todo="";
 if(me.role==="client"){
  const r=D.offers.filter(o=>o.st==="open"&&o.turn==="client");
  if(r.length)todo+=`<div class="card"><h3>Offers awaiting your decision</h3>${r.slice(0,5).map(o=>{const l=L(o.load);return `<div class="row-item" onclick="openLoad(${o.load})"><div><b>${esc(uname(o.by))}</b> offered ${money(o.price)} for ${o.t} t<div class="muted small">${esc(l?l.from+" → "+l.to:"")}</div></div>${pill(o.st,stLabel[o.st])}</div>`;}).join("")}</div>`;
 } else if(carrierRole(me.role)&&!me.ok){
  todo+=`<div class="notice warn">Your carrier account is pending verification. You can add trucks now; bidding opens after an admin approves you.</div>`;
 } else if(me.role==="admin"){
  const pending=D.users.filter(u=>u.role!=="admin"&&!u.ok);
  const disp=D.offers.filter(o=>o.st==="disputed");
  if(pending.length||disp.length){
   todo+=`<div class="card"><h3>Admin actions</h3>${pending.length?`<div class="row-item" onclick="go('users')"><div><b>${pending.length} account(s) pending verification</b><div class="muted small">Review carriers before they can bid</div></div><span class="pill pending">Review</span></div>`:""}${disp.length?`<div class="row-item" onclick="go('disputes')"><div><b>${disp.length} open dispute(s)</b><div class="muted small">Freeze funds until resolved</div></div><span class="pill disputed">Resolve</span></div>`:""}</div>`;
  }
 }
 const recent=[...D.loads].sort((a,b)=>b.id-a.id).slice(0,6);
 let activity="";
 if(me.role==="admin"){
  const offs=[...D.offers].sort((a,b)=>b.id-a.id).slice(0,8);
  activity=offs.length?offs.map(o=>{const l=L(o.load);return `<div class="row-item" onclick="openLoad(${o.load})"><div><b>${esc(uname(o.by))}</b> ${money(o.price)}<div class="muted small">${esc(l?l.from+" → "+l.to:"")}</div></div>${pill(o.st,stLabel[o.st]||o.st)}</div>`;}).join(""):`<div class="empty">No activity yet.</div>`;
 } else {
  const ns=D.notes||[];
  activity=ns.length?ns.slice(0,8).map(n=>`<div class="note-row"><span>${n.read?"":"● "}${esc(n.x)}</span><span class="muted small">${esc(n.at)}</span></div>`).join(""):`<div class="empty">No activity yet.</div>`;
 }
 return `${dashboardHeroHTML()}<div class="kpi-grid">${kpis}</div>${todo}
 <div class="dash-grid">
  <div class="card"><div class="section-head"><h2>Recent loads</h2><button class="btn ghost sm" onclick="go('loads')">View all</button></div>${recent.length?recent.map(miniLoadRow).join(""):`<div class="empty">No loads yet.</div>`}</div>
  <div class="card"><div class="section-head"><h2>Activity</h2><button class="btn ghost sm" onclick="go('alerts')">Alerts</button></div>${activity}</div>
 </div>`;
}
function postHTML(){
 const defFrom=me.city||"Harare";
 const defTo=defFrom==="Harare"?"Bulawayo":"Harare";
 return `<section class="card"><h2>Post a load</h2><p class="muted">Tell carriers what needs moving. The guide price is calculated from distance, weight and truck type.</p>
 <div class="form-grid">
  <label>From<select id="pf" onchange="updateEstimate()">${cityOptions(defFrom)}</select></label>
  <label>To<select id="pt" onchange="updateEstimate()">${cityOptions(defTo)}</select></label>
  <label>Goods<input id="pg" placeholder="e.g. 30 t maize, pallets of groceries"></label>
  <label>Weight (tonnes)<input id="pw" type="number" min="0.1" step="0.1" value="10" oninput="updateEstimate()"></label>
  <label>Truck type<select id="py" onchange="updateEstimate()">${Object.keys(TYPES).map(x=>`<option>${x}</option>`).join("")}</select></label>
  <label>Cargo category<select id="pc">${CATS.map(x=>`<option>${x}</option>`).join("")}</select></label>
  <label>Pickup date<input id="pd" type="date"></label>
  <label>Notes for drivers<input id="pi" placeholder="Loading hours, site contact, packaging"></label>
  <label class="check"><input id="ph" type="checkbox" onchange="updateEstimate()"> Hazardous cargo (+20%)</label>
 </div>
 <div class="est-box" id="est">Enter details to see an estimated guide price.</div>
 <div class="form-actions"><button class="btn primary" onclick="postLoad()">Post load</button></div>
 </section>`;
}
function updateEstimate(){
 const f=$("pf"),t=$("pt"),w=$("pw"),ty=$("py"),h=$("ph");
 if(!f||!t||!C[f.value]||!C[t.value])return;
 const k=Math.round(km(C[f.value],C[t.value])*1.3);
 const pr=guidePrice(k,Number(w.value)||0,{type:ty.value,haz:h.checked});
 $("est").innerHTML=`Estimated distance <b>${k} km</b> (road estimate) · guide price <b>${money(pr)}</b>`;
}
async function postLoad(){
 const ok=await api("post",{from:v("pf"),to:v("pt"),t:v("pw"),goods:v("pg"),type:v("py"),cat:v("pc"),haz:$("ph").checked,date:v("pd"),info:v("pi")});
 if(!ok)return;
 toast("Load posted","ok");
 view="loads";
 const l=D.loads.filter(x=>x.by===me.id).sort((a,b)=>b.id-a.id)[0];
 renderApp();
 if(l)openLoad(l.id);
}
function sortOptions(){
 const sort=filters.sort||(carrierRole(me.role)?"near":"new");
 return `<option value="near" ${sort==="near"?"selected":""}>Nearest pickup</option><option value="new" ${sort==="new"?"selected":""}>Newest</option><option value="price" ${sort==="price"?"selected":""}>Highest price</option><option value="weight" ${sort==="weight"?"selected":""}>Heaviest</option><option value="route" ${sort==="route"?"selected":""}>Longest route</option>`;
}
function loadsShellHTML(){
 return `<section class="card filter-bar">
  <label>Search<input placeholder="Goods, city, category" value="${esc(filters.q)}" oninput="setFilter('q',this.value)"></label>
  <label>From<select onchange="setFilter('from',this.value)"><option value="">Any origin</option>${cityOptions(filters.from)}</select></label>
  <label>To<select onchange="setFilter('to',this.value)"><option value="">Any destination</option>${cityOptions(filters.to)}</select></label>
  <label>Category<select onchange="setFilter('cat',this.value)"><option value="">Any category</option>${CATS.map(c=>`<option ${filters.cat===c?"selected":""}>${esc(c)}</option>`).join("")}</select></label>
  <label>Sort<select onchange="setFilter('sort',this.value)">${sortOptions()}</select></label>
 </section><div id="loadList"></div>`;
}
function renderLoadsList(){
 const el=$("loadList");if(!el)return;
 let ls=[...D.loads];
 if(me.role==="client")ls=ls.filter(l=>l.by===me.id);
 if(filters.q){const q=filters.q.toLowerCase();ls=ls.filter(l=>(l.goods+" "+l.from+" "+l.to+" "+(l.cat||"")).toLowerCase().includes(q));}
 if(filters.from)ls=ls.filter(l=>l.from===filters.from);
 if(filters.to)ls=ls.filter(l=>l.to===filters.to);
 if(filters.cat)ls=ls.filter(l=>(l.cat||"Other")===filters.cat);
 const sort=filters.sort||(carrierRole(me.role)?"near":"new");
 if(sort==="near"){const base=C[me.city]||C["Harare"];ls.sort((a,b)=>km(base,C[a.from])-km(base,C[b.from]));}
 else if(sort==="price")ls.sort((a,b)=>b.price-a.price);
 else if(sort==="weight")ls.sort((a,b)=>b.t-a.t);
 else if(sort==="route")ls.sort((a,b)=>b.km-a.km);
 else ls.sort((a,b)=>b.id-a.id);
 el.innerHTML=ls.length?ls.map(loadCard).join(""):`<div class="card empty">No loads match these filters.</div>`;
}
function loadCard(l){
 const left=Math.max(0,l.t-(l.filled||0));
 const [sk,sl]=loadStatus(l);
 const cat=l.cat||"Other";
 const owner=me.id===l.by;
 const myOffer=D.offers.find(o=>o.load===l.id&&o.by===me.id&&!["rejected","refunded"].includes(o.st));
 const offCount=D.offers.filter(o=>o.load===l.id).length;
 const cross=(country(l.from)!==country(l.to));
 let badges=pill(sk,sl)+pill("cat",cat)+(l.haz?pill("hazard","Hazardous"):"")+(cross?pill("intl","Cross-border"):"");
 if(myOffer&&carrierRole(me.role))badges+=pill(myOffer.st,"Your offer: "+(stLabel[myOffer.st]||myOffer.st));
 let actions=`<button class="btn ghost sm" onclick="openLoad(${l.id})">View details</button>`;
 if(carrierRole(me.role)&&!l.cancelled&&left>0&&!myOffer){
  actions+=me.ok?`<button class="btn primary sm" onclick="openLoad(${l.id})">Place bid</button>`:`<span class="pill pending">Awaiting verification</span>`;
 }
 if(owner&&offCount>0)actions+=`<button class="btn accent sm" onclick="openLoad(${l.id})">Review offers (${offCount})</button>`;
 if(owner&&!l.cancelled&&(l.filled||0)===0)actions+=`<button class="btn danger-ghost sm" onclick="cancelLoad(${l.id})">Cancel</button>`;
 return `<section class="card load-card">
  <div class="load-head"><div><h3>${esc(l.from)} → ${esc(l.to)}</h3><div class="muted small">${esc(l.goods)}</div></div><div class="badges">${badges}</div></div>
  <div class="load-meta">
   <div><span class="muted">Weight</span><b>${l.t} t</b><small>${left>0?left+" t open":"fully booked"}</small></div>
   <div><span class="muted">Distance</span><b>${l.km} km</b><small>${l.est?"estimate":"road"}</small></div>
   <div><span class="muted">Truck</span><b>${esc(l.type||"Flatbed")}</b><small>${l.date?"Pickup "+esc(l.date):"Flexible"}</small></div>
   <div><span class="muted">Guide price</span><b>${money(l.price)}</b><small>client budget guide</small></div>
  </div>
  ${l.info?`<div class="note">${esc(l.info)}</div>`:""}
  <div class="load-foot"><div class="client-line">${esc(uname(l.by))}${stars(l.by)} ${U(l.by)&&U(l.by).ok?'<span class="pill ok">Verified</span>':""} <span class="muted">· ${esc(country(l.from))} → ${esc(country(l.to))}</span></div><div class="actions">${actions}</div></div>
 </section>`;
}
function dealsHTML(){
 const ds=deals().sort((a,b)=>b.id-a.id);
 if(!ds.length)return `<div class="card empty">No deals yet. Once an offer is accepted it will appear here.</div>`;
 return ds.map(o=>{
  const l=L(o.load);if(!l)return "";
  const c=U(o.by),cl=U(l.by);
  const other=me.id===l.by?c:me.id===o.by?cl:null;
  const names=other?esc(other.name):esc((c?c.name:"")+" / "+(cl?cl.name:""));
  return `<section class="card deal-card"><div class="load-head"><div><h3>${esc(l.from)} → ${esc(l.to)}</h3><div class="muted small">${esc(l.goods)} · ${o.t} t · ${names}</div></div><div class="badges">${pill(o.st,stLabel[o.st]||o.st)}</div></div>
   <div class="load-foot"><div><b>${money(o.price)}</b> <span class="muted">offer price</span></div><div class="actions"><button class="btn ghost sm" onclick="openLoad(${l.id})">Open deal</button></div></div></section>`;
 }).join("");
}
function fleetHTML(){
 const trucks=me.fleet||[];
 return `<section class="card"><h2>My fleet</h2>${me.ok?"":'<div class="notice warn">Your account is pending verification. You can add trucks now; bidding opens after an admin approves you.</div>'}
  <div class="form-grid">
   <label>Registration<input id="vr" placeholder="e.g. ABC 1234"></label>
   <label>Capacity (t)<input id="vc" type="number" step="0.5" placeholder="30"></label>
   <label>Licence no.<input id="vl"></label>
   <label>Insurance expiry<input id="vi" type="date"></label>
   <label>Fitness expiry<input id="vf" type="date"></label>
  </div>
  <div class="form-actions"><button class="btn primary" onclick="addTruck()">Add truck</button></div>
 </section>
 <section class="card"><h3>Registered trucks (${trucks.length})</h3>${trucks.length?trucks.map(t=>`<div class="truck-row"><div><b>${esc(t.reg)}</b> · ${t.cap} t<br><span class="muted small">Licence ${esc(t.lic)} · insurance ${esc(t.ins)} · fitness ${esc(t.fit)}</span></div><button class="btn danger-ghost sm" onclick="delTruck(${t.id})">Remove</button></div>`).join(""):'<div class="muted">No trucks added yet.</div>'}</section>`;
}
function alertsHTML(){
 const ns=D.notes||[];
 return `<section class="card"><div class="section-head"><h2>Alerts</h2><button class="btn ghost sm" onclick="markRead()">Mark all read</button></div>${ns.length?ns.map(n=>`<div class="note-row ${n.read?"":"unread"}"><span>${n.read?"":"● "}${esc(n.x)}</span><span class="muted small">${esc(n.at)}</span></div>`).join(""):'<div class="empty">No alerts yet.</div>'}</section>`;
}
function profileHTML(){
 return `<section class="card"><h2>Profile</h2>
  <div class="profile-grid">
   <div><span class="muted">Name</span><b>${esc(me.name)}</b></div>
   <div><span class="muted">Role</span><b>${roles[me.role]}</b></div>
   <div><span class="muted">Status</span><b>${me.ok?"Verified":"Pending verification"}</b></div>
   <div><span class="muted">Rating</span><b>${me.stars?"★ "+esc(me.stars):"No ratings yet"}</b></div>
  </div>
  <h3>Contact & location</h3>
  <div class="form-grid">
   <label>WhatsApp number<input id="pp" value="${esc(me.phone||"")}" placeholder="263771234567"></label>
   <label>Based in<select id="pcity">${cityOptions(me.city)}</select></label>
  </div>
  <div class="form-actions"><button class="btn primary" onclick="saveProfile()">Save profile</button></div>
 </section>
 <section class="card"><h3>Change PIN</h3>
  <div class="form-grid"><label>Current PIN<input id="po" type="password"></label><label>New PIN<input id="pn" type="password"></label></div>
  <div class="form-actions"><button class="btn primary" onclick="changePin()">Change PIN</button></div>
 </section>`;
}
function usersHTML(){
 const list=[...D.users].sort((a,b)=>String(a.role).localeCompare(String(b.role))||String(a.name).localeCompare(String(b.name)));
 return `<div class="section-head"><h2>Users (${list.length})</h2><span class="muted small">Admin view</span></div>
 <div class="user-grid">${list.map(u=>{
  const fleet=(u.fleet||[]).map(t=>`${esc(t.reg)} (${t.cap}t)`).join(", ");
  let actions="";
  if(u.role!=="admin"&&!u.ok)actions+=`<button class="btn primary sm" onclick="verifyUser(${u.id})">Verify</button>`;
  if(u.role!=="admin"&&u.id!==me.id)actions+=`<button class="btn ${u.off?"":"danger-ghost"} sm" onclick="toggleSuspend(${u.id})">${u.off?"Restore":"Suspend"}</button>`;
  return `<div class="user-card2">
   <div class="load-head"><div><b>${esc(u.name)}</b><div class="muted small">${roles[u.role]} · ${esc(u.city)}, ${esc(country(u.city))}</div></div><div class="badges">${u.ok?pill("ok","Verified"):pill("pending","Pending")}${u.off?pill("disputed","Suspended"):""}</div></div>
   <div class="muted small" style="margin-top:6px">${u.phone?"WhatsApp: "+esc(u.phone):"No phone"} · ${u.stars?"★ "+esc(u.stars):"No ratings"}</div>
   ${fleet?`<div class="muted small" style="margin-top:4px">Fleet: ${fleet}</div>`:""}
   <div class="form-actions">${actions}</div>
  </div>`;
 }).join("")}</div>`;
}
function disputesHTML(){
 const ds=D.offers.filter(o=>o.st==="disputed");
 if(!ds.length)return `<div class="card empty">No open disputes.</div>`;
 return ds.map(o=>{const l=L(o.load);if(!l)return "";return `<section class="card"><div class="load-head"><div><h3>${esc(l.from)} → ${esc(l.to)}</h3><div class="muted small">${esc(l.goods)} · ${money(o.price)}</div></div>${pill(o.st,stLabel[o.st])}</div>${offerCard(o,l)}</section>`;}).join("");
}
function addTruck(){api("truck",{reg:v("vr"),cap:v("vc"),lic:v("vl"),ins:v("vi"),fit:v("vf")}).then(ok=>{if(ok)toast("Truck added","ok");});}
function delTruck(id){if(confirm("Remove this truck?"))api("del_truck",{id}).then(ok=>{if(ok)toast("Truck removed");});}
function saveProfile(){api("profile",{phone:v("pp"),city:v("pcity")}).then(ok=>{if(ok)toast("Profile saved","ok");});}
function changePin(){api("pin",{old:v("po"),new:v("pn")}).then(ok=>{if(ok)toast("PIN changed","ok");});}
function verifyUser(id){api("verify",{id}).then(ok=>{if(ok)toast("User verified","ok");});}
function toggleSuspend(id){api("suspend",{id}).then(ok=>{if(ok)toast("Account updated");});}
function markRead(){api("read").then(ok=>{if(ok)toast("Alerts marked read");});}
function cancelLoad(id){if(confirm("Cancel this load?"))api("cancel",{id}).then(ok=>{if(ok)toast("Load cancelled");});}
function sendBid(lid){api("bid",{id:lid,t:v("bidT"),price:v("bidP")}).then(ok=>{if(ok)toast("Offer sent to client","ok");});}
function acceptOffer(id){const o=O(id);if(!o)return;api("accept",{id,price:o.price}).then(ok=>{if(ok)toast("Offer accepted","ok");});}
function counterOffer(id){api("counter",{id,price:v("c"+id)}).then(ok=>{if(ok)toast("Counter offer sent","ok");});}
function rejectOffer(id){if(confirm("Reject this offer?"))api("reject",{id}).then(ok=>{if(ok)toast("Offer rejected");});}
function payOffer(id){if(confirm("Simulate paying into escrow?"))api("pay",{id}).then(ok=>{if(ok)toast("Payment held in escrow","ok");});}
function markLoaded(id){api("loaded",{id}).then(ok=>{if(ok)toast("Marked as loaded. Release the delivery code to the carrier.","ok");});}
function confirmDelivery(id){api("deliver",{id,code:v("d"+id)}).then(ok=>{if(ok)toast("Delivery confirmed","ok");});}
function settleOffer(id,st){api("settle",{id,st}).then(ok=>{if(ok)toast("Dispute settled: "+st,"ok");});}
function rateOffer(id,n){api("rate",{id,n}).then(ok=>{if(ok)toast("Rating saved","ok");});}
function sendMsg(id){const x=v("s"+id);if(!x)return;api("send",{id,x});}
function raiseDispute(id){const x=prompt("What went wrong? (late, damaged, missing)");if(x)api("dispute",{id,x}).then(ok=>{if(ok)toast("Dispute raised");});}
function shareLoc(id){
 if(!navigator.geolocation)return toast("This browser has no GPS","err");
 navigator.geolocation.getCurrentPosition(async g=>{
  if(await api("locate",{id,lat:g.coords.latitude,lon:g.coords.longitude})){toast("Location shared","ok");if(selected)drawLoad(L(selected));}
 },()=>toast("Allow location access. Phones need HTTPS.","err"));
}
function uploadPhoto(id,f){
 if(!f)return;
 const i=new Image();
 i.onload=()=>{
  const c=document.createElement("canvas");
  c.width=400;c.height=400*i.height/i.width;
  c.getContext("2d").drawImage(i,0,0,c.width,c.height);
  api("photo",{id,photo:c.toDataURL("image/jpeg",.6)}).then(ok=>{if(ok)toast("Proof uploaded","ok");});
 };
 i.src=URL.createObjectURL(f);
}
function openLoad(id){selected=id;drawLoad(L(id));renderModal();}
function closeModal(){selected=null;$("modalRoot").innerHTML="";if(map&&(view==="dashboard"||view==="loads"))showAllLoads();}
function renderModal(){
 const root=$("modalRoot");
 if(!selected){root.innerHTML="";return;}
 const l=L(selected);
 if(!l){selected=null;root.innerHTML="";return;}
 const left=Math.max(0,l.t-(l.filled||0));
 const [sk,sl]=loadStatus(l);
 const offs=D.offers.filter(o=>o.load===l.id&&(me.role==="admin"||me.id===l.by||me.id===o.by));
 const cross=(country(l.from)!==country(l.to));
 let bidForm="";
 if(carrierRole(me.role)&&!l.cancelled&&left>0&&!offs.some(o=>o.by===me.id&&o.st==="open")){
  if(!me.ok)bidForm=`<div class="notice warn">Bidding opens after an admin verifies your account.</div>`;
  else {
   const t=Math.min(left,30);
   bidForm=`<div class="bid-box card" style="margin-top:12px"><h4>Place an offer</h4>
    <div class="form-grid"><label>Tonnes<input id="bidT" type="number" min="0.1" max="${left}" step="0.1" value="${t}"></label><label>Your price (USD)<input id="bidP" type="number" value="${guidePrice(l.km,t,l)}"></label></div>
    <div class="form-actions"><button class="btn primary" onclick="sendBid(${l.id})">Send offer</button></div></div>`;
  }
 }
 const offersHtml=offs.length?offs.map(o=>offerCard(o,l)).join(""):`<div class="empty">No offers yet.</div>`;
 root.innerHTML=`<div class="modal-backdrop" onclick="if(event.target===this)closeModal()"><div class="modal">
  <div class="modal-head"><div><h2>${esc(l.from)} → ${esc(l.to)}</h2><div class="muted">${esc(l.goods)}</div></div><button class="icon-btn" onclick="closeModal()">✕</button></div>
  <div class="modal-body">
   <div class="badges" style="justify-content:flex-start">${pill(sk,sl)}${pill("cat",l.cat||"Other")}${l.haz?pill("hazard","Hazardous"):""}${cross?pill("intl","Cross-border"):""}</div>
   <div class="detail-grid">
    <div><span class="muted">Weight</span><b>${l.t} t</b><small>${left>0?left+" t open":"fully booked"}</small></div>
    <div><span class="muted">Distance</span><b>${l.km} km</b><small>${l.est?"estimate":"road"}</small></div>
    <div><span class="muted">Truck type</span><b>${esc(l.type||"Flatbed")}</b></div>
    <div><span class="muted">Guide price</span><b>${money(l.price)}</b></div>
    <div><span class="muted">Pickup</span><b>${l.date?esc(l.date):"Flexible"}</b></div>
    <div><span class="muted">Client</span><b>${esc(uname(l.by))}${stars(l.by)}</b></div>
   </div>
   ${l.info?`<div class="note">${esc(l.info)}</div>`:""}
   ${cross?`<div class="notice">Cross-border shipment: confirm passports, permits, customs declaration, commercial invoice and transit insurance before loading.</div>`:""}
   ${me.id===l.by&&!l.cancelled&&(l.filled||0)===0?`<div class="form-actions"><button class="btn danger-ghost sm" onclick="cancelLoad(${l.id})">Cancel this load</button></div>`:""}
   ${bidForm}
   <h3 class="section-title">Offers & messages</h3>
   ${offersHtml}
  </div></div></div>`;
}
function offerCard(o,l){
 const c=U(o.by)||{name:"Carrier"};
 const cl=U(l.by)||{name:"Client"};
 const client=me.id===l.by,carrier=me.id===o.by;
 const mine=client||carrier;
 const myTurn=mine&&o.st==="open"&&((me.id===l.by)===(o.turn==="client"));
 const live=o.st==="held"||o.st==="loaded";
 let act="";
 const contact=u=>u&&u.phone?`${esc(u.name)}: ${esc(u.phone)} <a href="https://wa.me/${u.phone}" target="_blank" rel="noopener">Open WhatsApp</a>`:"";
 if(myTurn){
  act+=`<div class="offer-actions"><button class="btn primary sm" onclick="acceptOffer(${o.id})">Accept ${money(o.price)}</button><input id="c${o.id}" type="number" placeholder="Counter price"><button class="btn sm" onclick="counterOffer(${o.id})">Counter</button><button class="btn danger-ghost sm" onclick="rejectOffer(${o.id})">Reject</button></div>`;
 } else if(mine&&o.st==="open"){
  act+=`<div class="muted small">Waiting for the other side to reply to your price.</div>`;
 }
 if(mine&&o.st!=="rejected"){
  act+=`<div class="msg-form"><input id="s${o.id}" placeholder="Write a message"><button class="btn sm" onclick="sendMsg(${o.id})">Send</button></div>`;
 }
 if(o.st!=="open"&&o.st!=="rejected"&&(mine||me.role==="admin")){
  const a=contact(cl),b=contact(c);
  if(a||b)act+=`<div class="contacts">${a}${b}</div>`;
 }
 if(o.st==="accepted"&&client){
  act+=`<button class="btn accent" onclick="payOffer(${o.id})">Pay ${money(o.price)} into escrow (simulated)</button>`;
 }
 if(live&&client){
  act+=`<div class="code-box">Delivery code for your receiver: <b>${esc(o.code||"")}</b></div>`;
 }
 if(o.st==="held"&&client){
  act+=`<button class="btn primary sm" onclick="markLoaded(${o.id})">Goods are loaded</button>`;
 }
 if(live&&carrier){
  act+=`<div class="carrier-tools"><button class="btn sm" onclick="shareLoc(${o.id})">Share location</button><label class="file-btn">Proof photo<input type="file" accept="image/*" onchange="uploadPhoto(${o.id},this.files[0])"></label><input id="d${o.id}" placeholder="Delivery code"><button class="btn primary sm" onclick="confirmDelivery(${o.id})">Confirm delivery</button></div>`;
 }
 if(live&&mine){
  act+=`<button class="btn danger-ghost sm" onclick="raiseDispute(${o.id})">Raise a dispute</button>`;
 }
 if(o.photo&&(mine||me.role==="admin")){
  act+=`<div class="proof"><img src="${o.photo}" alt="Delivery proof"></div>`;
 }
 if(o.st==="disputed"){
  act+=me.role==="admin"?`<div class="offer-actions"><button class="btn primary sm" onclick="settleOffer(${o.id},'released')">Pay carrier</button><button class="btn danger-ghost sm" onclick="settleOffer(${o.id},'refunded')">Refund client</button></div>`:`<div class="notice warn">Funds are frozen until an admin reviews this dispute.</div>`;
 }
 if(o.st==="released"){
  act+=`<div class="notice ok">Delivered. Carrier receives ${moneyExact(o.price*0.93)}, platform fee ${moneyExact(o.price*0.07)}.</div>`;
 }
 if(["released","refunded"].includes(o.st)&&mine&&!((o.rate||{})[me.id])){
  const btns=[1,2,3,4,5].map(n=>`<button class="btn ghost sm" onclick="rateOffer(${o.id},${n})">${n}★</button>`).join(" ");
  act+=`<div class="rate-row">Rate the other side: ${btns}</div>`;
 }
 if(o.st==="accepted"&&mine){
  const other=client?c:cl;
  if(other.phone){
   const txt=encodeURIComponent("LoadLink: offer accepted, "+l.from+" to "+l.to+", "+o.t+" t, $"+o.price);
   act+=`<div class="contacts"><a target="_blank" rel="noopener" href="https://wa.me/${other.phone}?text=${txt}">Send WhatsApp alert</a></div>`;
  }
 }
 const events=(o.events||[]).map(e=>`<div class="event"><span>${esc(e.at||"")}</span>${esc(stLabel[e.st]||e.st)}${e.note?" · "+esc(e.note):""}</div>`).join("");
 const msgs=(o.msgs||[]).map(m=>`<div class="msg ${m.by===me.id?"me":""}"><b>${esc(uname(m.by))}:</b> ${esc(m.x)}</div>`).join("");
 return `<div class="offer-card">
  <div class="offer-head">
   <div><b>${esc(c.name)}</b>${stars(o.by)} ${c.ok?'<span class="pill ok">Verified</span>':""} <span class="muted">offers ${o.t} t</span></div>
   <div class="offer-price">${money(o.price)} ${pill(o.st,stLabel[o.st]||o.st)}</div>
  </div>
  ${msgs?`<div class="msgs">${msgs}</div>`:""}
  ${act}
  ${events?`<div class="timeline">${events}</div>`:""}
 </div>`;
}
function ensureMap(){
 if(map){map.invalidateSize();return;}
 if(!window.L){$("map").innerHTML='<div class="map-fallback">Map library could not load. Check your connection.</div>';return;}
 map=window.L.map("map",{zoomControl:true,attributionControl:true}).setView([-19.5,29],5);
 window.L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",{maxZoom:19,attribution:"© OpenStreetMap contributors"}).addTo(map);
 layer=window.L.layerGroup().addTo(map);
 setTimeout(()=>{if(map)map.invalidateSize();},120);
}
window.addEventListener("resize",()=>{if(map)map.invalidateSize();});
async function road(a,b){
 const key=a.join(",")+"|"+b.join(",");
 if(routeCache[key])return routeCache[key];
 try{
  const r=await fetch("https://router.project-osrm.org/route/v1/driving/"+a[1]+","+a[0]+";"+b[1]+","+b[0]+"?overview=full&geometries=geojson");
  const j=(await r.json()).routes[0];
  const out={k:Math.round(j.distance/1000),line:j.geometry.coordinates.map(p=>[p[1],p[0]]),est:false};
  routeCache[key]=out;return out;
 }catch(e){
  const out={k:Math.round(km(a,b)*1.3),line:[a,b],est:true};
  routeCache[key]=out;return out;
 }
}
async function drawLoad(l){
 if(!l||!map)return;
 const r=await road(C[l.from],C[l.to]);
 if(selected!==l.id)return;
 layer.clearLayers();
 window.L.polyline(r.line,{color:"#0f766e",weight:5,opacity:.85}).addTo(layer);
 [["Pickup: "+l.from,C[l.from]],["Drop: "+l.to,C[l.to]]].forEach(p=>{
  window.L.circleMarker(p[1],{radius:8,color:"#f2b705",weight:3,fillColor:"#f2b705",fillOpacity:.9}).bindTooltip(esc(p[0])).addTo(layer);
 });
 D.offers.filter(o=>o.load===l.id&&o.pos).forEach(o=>{
  window.L.marker(o.pos).bindTooltip("🚚 "+esc(uname(o.by))).addTo(layer);
 });
 map.fitBounds(r.line,{padding:[30,30]});
 $("mapInfo").textContent=l.from+" → "+l.to+" · "+r.k+" km"+(r.est?" (est.)":"");
}
function showAllLoads(){
 selected=null;
 if(!map)return;
 layer.clearLayers();
 $("mapInfo").textContent="All open loads";
 const ls=D.loads.filter(l=>!l.cancelled&&(l.filled||0)<l.t);
 ls.forEach(l=>{
  window.L.circleMarker(C[l.from],{radius:7,color:"#0f766e",weight:2,fillColor:"#14b8a6",fillOpacity:.8})
   .bindTooltip(esc(l.from+" → "+l.to+" · "+l.t+" t"))
   .on("click",()=>openLoad(l.id)).addTo(layer);
 });
 D.offers.filter(o=>o.pos&&(me.role==="admin"||me.id===o.by||(L(o.load)&&me.id===L(o.load).by))).forEach(o=>{
  window.L.marker(o.pos).bindTooltip("🚚 "+esc(uname(o.by))).addTo(layer);
 });
 if(ls.length){
  const pts=ls.map(l=>C[l.from]);
  map.fitBounds(window.L.latLngBounds(pts),{padding:[40,40],maxZoom:7});
 } else {
  map.setView([-20,30],5);
 }
}
load(true);
setInterval(()=>load(),4000);
</script></body></html>
'''

PAGE = (PAGE.replace('/*CITIES*/{}', json.dumps(C, separators=(",", ":")))
            .replace('/*COUNTRY*/{}', json.dumps(COUNTRY, separators=(",", ":")))
            .replace('/*TYPES*/{}', json.dumps(TYPES, separators=(",", ":")))
            .replace('/*CATS*/[]', json.dumps(list(CATEGORIES), separators=(",", ":"))))

if __name__ == "__main__":
    S = init()
    port = int(os.environ.get("PORT", 8000))
    print(f"LoadLink running on http://localhost:{port}", flush=True)
    ThreadingHTTPServer((os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"), port), H).serve_forever()
