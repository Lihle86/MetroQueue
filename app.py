import os, re, io, json, base64, secrets, sqlite3, threading
from flask import (Flask, request, render_template_string, session, redirect,
                   jsonify, abort, Response)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix

try:
    import qrcode, qrcode.image.svg
except Exception:
    qrcode = None
try:
    from pywebpush import webpush, WebPushException
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    PUSH_OK = True
except Exception:
    PUSH_OK = False

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
app.secret_key = os.environ["SECRET_KEY"]
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=60*60*24*30)
NEAR = 5

# ---------- DATABASE (Postgres if DATABASE_URL is set, else local SQLite) ----------
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
PG = DATABASE_URL.startswith("postgresql")
if PG:
    import psycopg2, psycopg2.extras
    IntegrityError = psycopg2.IntegrityError
else:
    IntegrityError = sqlite3.IntegrityError
    SQLITE_FILE = "queue.db"

class DB:
    def __enter__(self):
        if PG:
            self.conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            self.conn = sqlite3.connect(SQLITE_FILE)
            self.conn.row_factory = sqlite3.Row
        return self
    def __exit__(self, et, ev, tb):
        if et: self.conn.rollback()
        else: self.conn.commit()
        self.conn.close()
        return False
    def execute(self, sql, params=()):
        if PG: sql = sql.replace("?", "%s")
        cur = self.conn.cursor()
        cur.execute(sql, params)
        return cur
    def insert(self, sql, params=()):
        if PG:
            cur = self.execute(sql + " RETURNING id", params)
            return cur.fetchone()["id"]
        return self.execute(sql, params).lastrowid

def db():
    return DB()

def init_db():
    pk = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    stmts = [
        f"CREATE TABLE IF NOT EXISTS admins(id {pk}, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL)",
        f"CREATE TABLE IF NOT EXISTS qgroups(id {pk}, admin_id INTEGER NOT NULL, name TEXT NOT NULL, slug TEXT UNIQUE NOT NULL)",
        f"CREATE TABLE IF NOT EXISTS queue(id {pk}, group_id INTEGER NOT NULL, number INTEGER NOT NULL, "
        "first_name TEXT, surname TEXT, status TEXT DEFAULT 'waiting', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
        "CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, value TEXT NOT NULL)",
        f"CREATE TABLE IF NOT EXISTS push_subs(id {pk}, group_id INTEGER NOT NULL, number INTEGER NOT NULL, "
        "endpoint TEXT UNIQUE NOT NULL, data TEXT NOT NULL, near_sent INTEGER DEFAULT 0, call_sent INTEGER DEFAULT 0)",
        "ALTER TABLE qgroups ADD COLUMN IF NOT EXISTS logo TEXT" if PG else "ALTER TABLE qgroups ADD COLUMN logo TEXT",
    ]
    for s in stmts:
        try:
            with db() as c: c.execute(s)
        except Exception as e:
            print("init_db:", str(e)[:120])
init_db()

# ---------- push keys (created once, kept in the database) ----------
def b64u(b): return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

def load_vapid():
    if not PUSH_OK: return None, None
    try:
        with db() as c:
            r = c.execute("SELECT value FROM settings WHERE k='vapid'").fetchone()
            if not r:
                key = ec.generate_private_key(ec.SECP256R1())
                prv = b64u(key.private_numbers().private_value.to_bytes(32, "big"))
                pub = b64u(key.public_key().public_bytes(
                    serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
                c.execute("INSERT INTO settings(k,value) VALUES('vapid',?) ON CONFLICT(k) DO NOTHING",
                          (pub + "|" + prv,))
        with db() as c:
            v = c.execute("SELECT value FROM settings WHERE k='vapid'").fetchone()["value"]
        pub, prv = v.split("|")
        return pub, prv
    except Exception as e:
        print("vapid:", str(e)[:120])
        return None, None
VAPID_PUB, VAPID_PRV = load_vapid()

def send_jobs(jobs):
    dead = []
    for sub_id, data, payload in jobs:
        try:
            webpush(subscription_info=json.loads(data), data=json.dumps(payload),
                    vapid_private_key=VAPID_PRV,
                    vapid_claims={"sub": "https://metroqueue.onrender.com"}, ttl=600)
        except WebPushException as e:
            code = getattr(getattr(e, "response", None), "status_code", None)
            if code in (404, 410): dead.append(sub_id)
        except Exception as e:
            print("push:", str(e)[:120])
    if dead:
        with db() as c:
            for i in dead: c.execute("DELETE FROM push_subs WHERE id=?", (i,))

def run_jobs(jobs):
    if jobs and VAPID_PRV:
        threading.Thread(target=send_jobs, args=(jobs,), daemon=True).start()

def notify_group(gid):
    if not (PUSH_OK and VAPID_PRV): return
    jobs = []
    with db() as c:
        g = c.execute("SELECT name, slug, COALESCE(LENGTH(logo),0) AS lv FROM qgroups WHERE id=?", (gid,)).fetchone()
        if not g: return
        st = {r["number"]: r["status"] for r in
              c.execute("SELECT number, status FROM queue WHERE group_id=?", (gid,)).fetchall()}
        waiting = sorted(n for n, s in st.items() if s == "waiting")
        ahead = {n: i for i, n in enumerate(waiting)}
        icon = f"/q/{g['slug']}/logo?v={g['lv']}" if g["lv"] else "/static/icon-192.png"
        for s in c.execute("SELECT * FROM push_subs WHERE group_id=?", (gid,)).fetchall():
            n, stt = s["number"], st.get(n)
            base = {"icon": icon, "url": f"/q/{g['slug']}/ticket/{n}"}
            if stt == "calling" and not s["call_sent"]:
                c.execute("UPDATE push_subs SET call_sent=1 WHERE id=?", (s["id"],))
                jobs.append((s["id"], s["data"], dict(base, title=f"{g['name']}: your turn!",
                    body=f"Number {n}, please go to the counter now.", tag="turn", urgent=True)))
            elif stt == "waiting" and ahead[n] <= NEAR and not s["near_sent"]:
                c.execute("UPDATE push_subs SET near_sent=1 WHERE id=?", (s["id"],))
                jobs.append((s["id"], s["data"], dict(base, title=f"{g['name']}: almost your turn",
                    body=f"Number {n}: {ahead[n]} ahead of you. Start heading to the office.", tag="near")))
            elif stt != "calling" and s["call_sent"]:
                c.execute("UPDATE push_subs SET call_sent=0 WHERE id=?", (s["id"],))
    run_jobs(jobs)

# ---------- helpers ----------
GCOLS = "id, admin_id, name, slug, COALESCE(LENGTH(logo),0) AS logo_v"

def group_by_slug(c, slug):
    g = c.execute(f"SELECT {GCOLS} FROM qgroups WHERE slug=?", (slug,)).fetchone()
    if not g: abort(404)
    return g

def my_group(c, gid):
    aid = session.get("admin_id")
    if not aid: return None
    return c.execute(f"SELECT {GCOLS} FROM qgroups WHERE id=? AND admin_id=?", (gid, aid)).fetchone()

def now_serving(c, gid):
    r = c.execute("SELECT number FROM queue WHERE group_id=? AND status='calling' "
                  "ORDER BY number DESC LIMIT 1", (gid,)).fetchone()
    if r: return r["number"]
    r = c.execute("SELECT MAX(number) AS m FROM queue WHERE group_id=? "
                  "AND status IN ('served','skipped')", (gid,)).fetchone()
    return r["m"] or 0

def make_slug(name):
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30] or "queue"
    return f"{base}-{secrets.token_hex(2)}"

HEAD = ("<meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta name='theme-color' content='#0a9f6e'>"
        "<link rel='icon' type='image/png' href='/static/favicon.png'>"
        "<link rel='apple-touch-icon' href='/static/apple-touch-icon.png'>"
        "<link rel='manifest' href='/static/manifest.json'>"
        "<style>button,.btn{font-size:1em;padding:8px 14px;border-radius:8px;border:1px solid #888;"
        "background:#f4f4f4;text-decoration:none;color:#000;display:inline-block;margin:2px}"
        "input,select{font-size:1em;padding:8px}</style>")
STYLE = HEAD + "<body style='font-family:sans-serif;max-width:700px;margin:20px auto;padding:0 12px'>"
LOGO = ("{% if g.logo_v %}<img src='/q/{{ g.slug }}/logo?v={{ g.logo_v }}' alt='' "
        "style='width:64px;height:64px;border-radius:50%;object-fit:cover;vertical-align:middle;margin-right:8px'>{% endif %}")
SHARE_JS = """<script>
function shareLink(url,title){
 if(navigator.share){navigator.share({title:title,text:'Join the queue for '+title,url:url}).catch(function(){});}
 else{window.open('https://wa.me/?text='+encodeURIComponent('Join the queue for '+title+': '+url),'_blank');}
}
function copyLink(url){
 if(navigator.clipboard){navigator.clipboard.writeText(url).then(function(){alert('Link copied');});}
 else{prompt('Copy this link',url);}
}
</script>"""
SHAREBOX = ("<p><button onclick='shareLink({{ link|tojson }},{{ g.name|tojson }})'>Share link</button>"
            "<a class='btn' target='_blank' href='https://wa.me/?text={{ ('Join the queue for ' ~ g.name ~ ': ' ~ link)|urlencode }}'>WhatsApp</a>"
            "<button onclick='copyLink({{ link|tojson }})'>Copy</button></p>" + SHARE_JS)

# ---------- PUBLIC ----------
HOME = STYLE + """
<h1>MetroQueue</h1>
<p>Join a queue from anywhere. Wait safely at home, use a restroom, or buy food until your number is near.</p>

<div style="background:#eaf7f0;border-left:4px solid #0a9f6e;padding:12px;border-radius:10px;margin:14px 0;">
  <b>Not sure which line to join? Ask MetroQueue AI</b>
  <p style="margin:6px 0;font-size:0.92em;">Type what you need (e.g., <i>"lost ID"</i>, <i>"clinic chronic pills"</i>, <i>"child immunisation"</i>, or <i>"SASSA card"</i>):</p>
  <input id="aiQuery" placeholder="Describe what you came for today..." style="width:100%;box-sizing:border-box;margin-bottom:8px;">
  <button type="button" onclick="askQueueAI()" style="background:#0a9f6e;color:#fff;border:none;font-weight:bold;width:100%;">Find My Exact Queue</button>
  <div id="aiResult" style="margin-top:10px;"></div>
</div>

<h3>Available queues</h3>
{% for g in groups %}
<p class="q-item" data-name="{{ g.name }}" data-slug="{{ g.slug }}">""" + LOGO + """<a style="font-size:1.2em;font-weight:bold;" href="/q/{{ g.slug }}">{{ g.name }}</a></p>
{% else %}<p>No queues yet.</p>{% endfor %}
<hr><a href="/admin">Organisation login / create a queue</a>

<script>
const AI_RULES = [
  { keys: ["child", "baby", "kids", "immunisation", "vaccine", "umntwana"], hint: "Child Health", docs: "Road to Health booklet & parent ID" },
  { keys: ["chronic", "club", "pills", "medication", "repeat", "amayeza", "diabetes", "bp"], hint: "Chronic", docs: "Green clinic card & chronic prescription" },
  { keys: ["no card", "new patient", "first time", "lost card", "open file", "andina"], hint: "No Clinic Card", docs: "South African ID / birth certificate & proof of address" },
  { keys: ["clinic", "sick", "pain", "flu", "1 day", "one day", "with card", "igula"], hint: "Clinic", docs: "Clinic card & ID / passport" },
  { keys: ["collect", "collection", "ready", "sms", "pickup", "thatha"], hint: "Collection", docs: "Old ID / receipt & SMS notification" },
  { keys: ["lost", "stolen", "damaged", "replace", "lahlekile"], hint: "Lost", docs: "SAPS police affidavit & proof of residence" },
  { keys: ["first", "start", "shoot", "new id", "apply", "qala"], hint: "First-Time", docs: "Birth certificate & parent/guardian ID" },
  { keys: ["birth", "death", "marriage", "certificate", "umtshato"], hint: "Certificate", docs: "Applicant ID & hospital/supporting notice" },
  { keys: ["old age", "pension", "disability", "medical", "umdala"], hint: "Old Age", docs: "Original ID & medical report (if disability)" },
  { keys: ["sassa card", "pin", "blocked", "expired", "renew", "ikhadi"], hint: "Card", docs: "Original ID & existing SASSA card" },
  { keys: ["sassa", "grant", "srd", "350", "appeal", "status", "isikhalazo"], hint: "SASSA", docs: "ID document & reference number" }
];

function askQueueAI() {
  const raw = document.getElementById("aiQuery").value.trim().toLowerCase();
  const box = document.getElementById("aiResult");
  const items = Array.from(document.querySelectorAll(".q-item"));
  if (!raw) { box.innerHTML = "<small>Please type what you need help with first.</small>"; return; }
  if (!items.length) { box.innerHTML = "<small>No active queues are open right now.</small>"; return; }

  let matchedRule = null;
  for (const r of AI_RULES) {
    if (r.keys.some(k => raw.includes(k))) { matchedRule = r; break; }
  }

  let bestEl = null;
  let bestScore = 0;
  items.forEach(el => {
    const name = el.dataset.name.toLowerCase();
    let score = 0;
    raw.split(/\s+/).forEach(w => { if (w.length > 2 && name.includes(w)) score += 3; });
    if (matchedRule && name.includes(matchedRule.hint.toLowerCase())) score += 6;
    if (score > bestScore) { bestScore = score; bestEl = el; }
  });

  const target = bestEl || items[0];
  const docs = matchedRule ? matchedRule.docs : "Please bring your ID or reference number.";
  box.innerHTML = `<div style="background:#fff;padding:10px;border-radius:8px;border:1px solid #0a9f6e;">
    <div><b>Recommended Line:</b> ${target.dataset.name}</div>
    <div style="margin:6px 0;font-size:0.9em;"><b>Bring with you:</b> ${docs}</div>
    <a class="btn" style="background:#0a9f6e;color:#fff;border:none;font-weight:bold;margin-top:4px;" href="/q/${target.dataset.slug}">Join ${target.dataset.name} &rarr;</a>
  </div>`;
}
</script>
"""


@app.route("/")
def home():
    with db() as c:
        groups = c.execute("SELECT name, slug, COALESCE(LENGTH(logo),0) AS logo_v FROM qgroups ORDER BY name").fetchall()
    return render_template_string(HOME, groups=groups)

JOIN = STYLE + "<h2>" + LOGO + """{{ g.name }}</h2>
<p>Now serving: <b>{{ now or '-' }}</b></p>
<form method="post">
  <input name="first_name" placeholder="First Name" maxlength="50" required><br><br>
  <input name="surname" placeholder="Surname" maxlength="50" required><br><br>
  <button style="font-size:1.2em">Get my number</button>
</form>
<hr><p><b>Invite others</b></p>""" + SHAREBOX + """
<img src="/q/{{ g.slug }}/qr.svg" alt="QR code" width="160" height="160">
"""

@app.route("/q/<slug>", methods=["GET", "POST"])
def join(slug):
    with db() as c:
        g = group_by_slug(c, slug)
        key = f"t_{g['id']}"
        n = session.get(key)
        if n:
            r = c.execute("SELECT status FROM queue WHERE group_id=? AND number=?", (g["id"], n)).fetchone()
            if r and r["status"] in ("waiting", "calling"):
                return redirect(f"/q/{slug}/ticket/{n}")
        if request.method == "POST":
            fn = request.form.get("first_name", "").strip()[:50]
            sn = request.form.get("surname", "").strip()[:50]
            if fn and sn:
                m = c.execute("SELECT COALESCE(MAX(number),0)+1 AS n FROM queue WHERE group_id=?",
                              (g["id"],)).fetchone()["n"]
                c.execute("INSERT INTO queue(group_id,number,first_name,surname) VALUES(?,?,?,?)",
                          (g["id"], m, fn, sn))
                session[key] = m; session.permanent = True
                return redirect(f"/q/{slug}/ticket/{m}")
        now = now_serving(c, g["id"])
    return render_template_string(JOIN, g=g, now=now, link=request.host_url + f"q/{slug}")

TICKET = STYLE + """
<div style="text-align:center">
<h3>""" + LOGO + """{{ g.name }}</h3>
<h3>Your number</h3><div style="font-size:90px;font-weight:bold">{{ n }}</div>
<h3>Now serving</h3><div id="now" style="font-size:60px;color:#c00">-</div>
<p id="msg" style="font-size:1.4em"></p>
<p><button id="alertBtn" style="font-size:1.1em" onclick="enableAlerts(true)">\U0001F514 Turn on phone alerts</button></p>
<p id="alertMsg"></p>
<details style="text-align:left"><summary>Alert sound (while this page is open)</summary>
 <p><select id="tone">
  <option value="chime">Chime</option><option value="beep">Beep</option>
  <option value="bell">Bell</option><option value="siren">Siren</option>
  <option value="custom">My own sound (from phone)</option><option value="off">No sound</option></select>
  <button onclick="playTone()">Test</button></p>
 <p>Choose a sound from your phone:<br><input type="file" id="pick" accept="audio/*"></p>
 <p><small>When the page is closed, the phone's own notification sound plays. To change it, press and hold a
 MetroQueue notification, open its settings and pick a sound.</small></p>
</details>
""" + SHAREBOX + """</div>
<script>
const NEAR={{ near }}, N={{ n }}, SLUG={{ g.slug|tojson }}, VAPID={{ vapid|tojson }};
const $=id=>document.getElementById(id);
let ctx;
const TONES={chime:[[880,.15],[1175,.15],[1568,.35]],beep:[[1000,.2],[0,.1],[1000,.2],[0,.1],[1000,.2]],
 bell:[[659,.4],[523,.7]],siren:[[700,.25],[900,.25],[700,.25],[900,.25],[700,.25],[900,.25]]};
function seq(s){
 ctx=ctx||new (window.AudioContext||window.webkitAudioContext)();
 let t=ctx.currentTime;
 for(const [f,d] of s){
  if(f){const o=ctx.createOscillator(),g=ctx.createGain();o.frequency.value=f;o.connect(g);g.connect(ctx.destination);
   g.gain.setValueAtTime(.4,t);g.gain.exponentialRampToValueAtTime(.001,t+d);o.start(t);o.stop(t+d);}
  t+=d+.03;
 }
}
function idb(){return new Promise((res,rej)=>{const r=indexedDB.open('mq',1);
 r.onupgradeneeded=()=>r.result.createObjectStore('s');r.onsuccess=()=>res(r.result);r.onerror=()=>rej(r.error);});}
async function idbSet(k,v){const d=await idb();return new Promise(r=>{const t=d.transaction('s','readwrite');
 t.objectStore('s').put(v,k);t.oncomplete=r;});}
async function idbGet(k){const d=await idb();return new Promise(r=>{const q=d.transaction('s').objectStore('s').get(k);
 q.onsuccess=()=>r(q.result);q.onerror=()=>r(null);});}
async function playTone(){
 const t=localStorage.tone||'chime';
 try{
  if(t==='off')return;
  if(t==='custom'){const b=await idbGet('custom');if(b){const a=new Audio(URL.createObjectURL(b));a.play();
   setTimeout(()=>a.pause(),15000);return;}}
  seq(TONES[t]||TONES.chime);
 }catch(e){}
}
$('tone').value=localStorage.tone||'chime';
$('tone').onchange=()=>{localStorage.tone=$('tone').value;};
$('pick').onchange=async e=>{const f=e.target.files[0];if(!f)return;await idbSet('custom',f);
 localStorage.tone='custom';$('tone').value='custom';playTone();};
function b64(s){const p='='.repeat((4-s.length%4)%4);const r=atob((s+p).replace(/-/g,'+').replace(/_/g,'/'));
 return Uint8Array.from([...r].map(c=>c.charCodeAt(0)));}
async function enableAlerts(ask){
 const m=$('alertMsg');
 try{
  if(!VAPID||!('serviceWorker' in navigator)||!('PushManager' in window)){
   if(ask)m.textContent='Phone alerts are not available here. Keep this page open.';return;}
  if(!ask&&Notification.permission!=='granted')return;
  const p=await Notification.requestPermission();
  if(p!=='granted'){m.textContent='Alerts are blocked. Allow notifications for this site in your browser settings.';return;}
  const reg=await navigator.serviceWorker.register('/sw.js');
  await navigator.serviceWorker.ready;
  let sub=await reg.pushManager.getSubscription();
  if(!sub)sub=await reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:b64(VAPID)});
  await fetch('/q/'+SLUG+'/api/push',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({n:N,sub:sub,welcome:!!ask})});
  $('alertBtn').style.display='none';m.textContent='Phone alerts are on.';
 }catch(e){m.textContent='Could not turn on alerts: '+e.message;}
}
let lastS=null,near=false;
async function poll(){
 try{
  const d=await (await fetch('/q/'+SLUG+'/api/status?n='+N)).json();
  $('now').textContent=d.now_serving||'-';
  let m='';
  if(d.my_status==='calling'){m='\U0001F514 Your turn! Go to the counter and confirm your name and surname.';
    document.body.style.background='#d4edda';
    if(lastS!=='calling'){navigator.vibrate&&navigator.vibrate([500,200,500,200,500]);playTone();}}
  else if(d.my_status==='served') m='\u2705 Done. Thank you!';
  else if(d.my_status==='skipped') m='You were skipped. Please see the staff.';
  else if(d.ahead<=NEAR){m='\u26A0\uFE0F Almost your turn. Start heading to the office ('+d.ahead+' ahead).';
    document.body.style.background='#fff3cd';
    if(!near){near=true;navigator.vibrate&&navigator.vibrate([300,100,300]);playTone();}}
  else m=d.ahead+' people ahead of you. You are free to move around.';
  lastS=d.my_status;
  $('msg').textContent=m;
 }catch(e){}
}
poll();setInterval(poll,3000);
enableAlerts(false);
</script>
"""

@app.route("/q/<slug>/ticket/<int:n>")
def ticket(slug, n):
    with db() as c:
        g = group_by_slug(c, slug)
        if not c.execute("SELECT 1 FROM queue WHERE group_id=? AND number=?", (g["id"], n)).fetchone():
            return redirect(f"/q/{slug}")
    return render_template_string(TICKET, g=g, n=n, near=NEAR, vapid=VAPID_PUB or "",
                                  link=request.host_url + f"q/{slug}")

@app.route("/q/<slug>/api/status")
def status(slug):
    n = request.args.get("n", type=int)
    with db() as c:
        g = group_by_slug(c, slug)
        out = {"now_serving": now_serving(c, g["id"])}
        if n:
            r = c.execute("SELECT status FROM queue WHERE group_id=? AND number=?", (g["id"], n)).fetchone()
            out["my_status"] = r["status"] if r else None
            out["ahead"] = c.execute("SELECT COUNT(*) AS k FROM queue WHERE group_id=? AND status='waiting' "
                                     "AND number<?", (g["id"], n)).fetchone()["k"]
    return jsonify(out)

@app.post("/q/<slug>/api/push")
def save_push(slug):
    body = request.get_json(silent=True) or {}
    n, sub = body.get("n"), body.get("sub") or {}
    endpoint = sub.get("endpoint", "")
    if not (isinstance(n, int) and endpoint.startswith("https://")): abort(400)
    with db() as c:
        g = group_by_slug(c, slug)
        if not c.execute("SELECT 1 FROM queue WHERE group_id=? AND number=?", (g["id"], n)).fetchone():
            abort(404)
        c.execute("DELETE FROM push_subs WHERE endpoint=?", (endpoint,))
        sid = c.insert("INSERT INTO push_subs(group_id,number,endpoint,data) VALUES(?,?,?,?)",
                       (g["id"], n, endpoint, json.dumps(sub)))
        icon = f"/q/{slug}/logo?v={g['logo_v']}" if g["logo_v"] else "/static/icon-192.png"
    if body.get("welcome"):
        run_jobs([(sid, json.dumps(sub), {"title": g["name"], "body": f"Alerts are on for number {n}.",
                                          "icon": icon, "url": f"/q/{slug}/ticket/{n}", "tag": "welcome"})])
    notify_group(g["id"])
    return jsonify(ok=True)

SW = """
self.addEventListener('install',function(e){self.skipWaiting();});
self.addEventListener('activate',function(e){e.waitUntil(self.clients.claim());});
self.addEventListener('push',function(e){
 var d={};try{d=e.data.json();}catch(x){}
 e.waitUntil(self.registration.showNotification(d.title||'MetroQueue',{
  body:d.body||'',icon:d.icon,badge:d.icon,tag:d.tag||'mq',renotify:true,
  requireInteraction:!!d.urgent,vibrate:[300,100,300,100,300],data:{url:d.url||'/'}}));
});
self.addEventListener('notificationclick',function(e){
 e.notification.close();
 var u=new URL(e.notification.data.url,self.location.origin).href;
 e.waitUntil(clients.matchAll({type:'window',includeUncontrolled:true}).then(function(w){
  for(var i=0;i<w.length;i++){if(w[i].url===u&&'focus' in w[i])return w[i].focus();}
  return clients.openWindow(u);}));
});
"""

@app.route("/sw.js")
def sw():
    return Response(SW, mimetype="application/javascript",
                    headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

@app.route("/q/<slug>/logo")
def logo(slug):
    with db() as c:
        r = c.execute("SELECT logo FROM qgroups WHERE slug=?", (slug,)).fetchone()
    if not r or not r["logo"]: abort(404)
    return Response(base64.b64decode(r["logo"]), mimetype="image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"})

@app.route("/q/<slug>/qr.svg")
def qr(slug):
    if qrcode is None: abort(404)
    with db() as c:
        group_by_slug(c, slug)
    img = qrcode.make(request.host_url + f"q/{slug}", image_factory=qrcode.image.svg.SvgPathImage, box_size=10)
    buf = io.BytesIO(); img.save(buf)
    return Response(buf.getvalue(), mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})

DISPLAY = HEAD + """
<body style="background:#111;color:#fff;font-family:sans-serif;text-align:center;margin:0;padding-top:4vh">
<div style="font-size:4vw">""" + LOGO.replace("64px", "8vw") + """{{ g.name }}</div>
<div style="font-size:5vw">NOW SERVING</div>
<div id="now" style="font-size:22vw;font-weight:bold;color:#ffcc00">-</div>
<div style="font-size:2vw">Scan to join, or go to: {{ url }}</div>
<img src="/q/{{ g.slug }}/qr.svg" alt="" style="background:#fff;padding:8px;width:14vw;height:14vw;margin-top:1vh">
<script>
async function poll(){try{const d=await (await fetch('/q/{{ g.slug }}/api/status')).json();
document.getElementById('now').textContent=d.now_serving||'-';}catch(e){}}
poll();setInterval(poll,2000);
</script></body>
"""

@app.route("/q/<slug>/display")
def display(slug):
    with db() as c:
        g = group_by_slug(c, slug)
    return render_template_string(DISPLAY, g=g, url=request.host_url + f"q/{slug}")

# ---------- ADMIN ACCOUNTS ----------
AUTH = STYLE + """
<h2>{{ title }}</h2>{{ error or '' }}
<form method="post">
  <input name="username" placeholder="Username" maxlength="40" required><br><br>
  <input type="password" name="password" placeholder="Password (min 8)" required><br><br>
  <button>{{ title }}</button>
</form>
<p>{% if title=='Login' %}<a href="/admin/register">Create an account</a>
   {% else %}<a href="/admin">Already have an account?</a>{% endif %}</p>
"""

@app.route("/admin", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        u = request.form.get("username", "").strip()
        with db() as c:
            r = c.execute("SELECT * FROM admins WHERE username=?", (u,)).fetchone()
        if r and check_password_hash(r["pw_hash"], request.form.get("password", "")):
            session["admin_id"] = r["id"]; session.permanent = True
            return redirect("/admin/dashboard")
        return render_template_string(AUTH, title="Login", error="Wrong username or password"), 401
    if session.get("admin_id"): return redirect("/admin/dashboard")
    return render_template_string(AUTH, title="Login")

@app.route("/admin/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        u = request.form.get("username", "").strip()
        p = request.form.get("password", "")
        if len(u) < 3 or len(p) < 8:
            return render_template_string(AUTH, title="Register", error="Username 3+ and password 8+ chars"), 400
        try:
            with db() as c:
                aid = c.insert("INSERT INTO admins(username,pw_hash) VALUES(?,?)",
                               (u, generate_password_hash(p)))
        except IntegrityError:
            return render_template_string(AUTH, title="Register", error="Username taken"), 409
        session["admin_id"] = aid; session.permanent = True
        return redirect("/admin/dashboard")
    return render_template_string(AUTH, title="Register")

DASH = STYLE + """
<h2>My groups</h2>
<p><small>These stay here until you delete them.</small></p>
{% for g in groups %}
<p>""" + LOGO + """<a style="font-size:1.2em;font-weight:bold;" href="/admin/g/{{ g.id }}">{{ g.name }}</a> &nbsp;<small>/q/{{ g.slug }}</small></p>
{% else %}<p>You have no groups yet.</p>{% endfor %}

<div style="background:#eaf7f0;border-left:4px solid #0a9f6e;padding:12px;border-radius:10px;margin:16px 0;">
  <b>Quick Setup: Add Department Lines (1-Tap)</b>
  <p style="margin:6px 0;font-size:0.9em;">Tap an organisation type to automatically create all its service queues:</p>
  <button type="button" onclick="seedDept('clinic')">+ Community Clinic</button>
  <button type="button" onclick="seedDept('home_affairs')">+ Home Affairs</button>
  <button type="button" onclick="seedDept('sassa')">+ SASSA Office</button>
  <button type="button" onclick="seedDept('private')">+ Private Company</button>
  <div id="seedStatus" style="margin-top:6px;font-size:0.9em;font-weight:bold;color:#0a9f6e;"></div>
</div>

<h3>Create a custom group</h3>
<form method="post" action="/admin/create">
  <input name="name" placeholder="e.g. SARS Cape Town or Reception" maxlength="60" required>
  <button style="background:#0a9f6e;color:#fff;border:none;font-weight:bold;">Create</button>
</form><br>
<form method="post" action="/admin/logout"><button>Logout</button></form>

<script>
const PRESETS = {
  clinic: [
    "Clinic - Child Health & Immunisation",
    "Clinic - Chronic Club (Medication)",
    "Clinic - 1-Day Visit (With Clinic Card)",
    "Clinic - New Patient (No Clinic Card)"
  ],
  home_affairs: [
    "Home Affairs - Smart ID & Passport Collection",
    "Home Affairs - First-Time ID Application",
    "Home Affairs - Lost or Damaged ID",
    "Home Affairs - Birth & Death Certificates"
  ],
  sassa: [
    "SASSA - Old Age & Disability Grants",
    "SASSA - Child Support & SRD Grants",
    "SASSA - Card Renewal & PIN Reset",
    "SASSA - Grant Status & Appeals"
  ],
  private: [
    "Private Desk - General Walk-In Service",
    "Private Desk - Collections & Drop-Offs",
    "Private Desk - Consultations & Accounts"
  ]
};

async function seedDept(type) {
  const list = PRESETS[type] || [];
  const status = document.getElementById("seedStatus");
  status.textContent = "Creating department lines...";
  for (const name of list) {
    const fd = new URLSearchParams();
    fd.append("name", name);
    await fetch("/admin/create", { method: "POST", body: fd });
  }
  status.textContent = "Done! Refreshing...";
  location.reload();
}
</script>
"""


@app.route("/admin/dashboard")
def dashboard():
    aid = session.get("admin_id")
    if not aid: return redirect("/admin")
    with db() as c:
        groups = c.execute(f"SELECT {GCOLS} FROM qgroups WHERE admin_id=? ORDER BY name", (aid,)).fetchall()
    return render_template_string(DASH, groups=groups)

@app.post("/admin/create")
def create_group():
    aid = session.get("admin_id")
    if not aid: return redirect("/admin")
    name = request.form.get("name", "").strip()[:60]
    if not name: return redirect("/admin/dashboard")
    with db() as c:
        gid = c.insert("INSERT INTO qgroups(admin_id,name,slug) VALUES(?,?,?)",
                       (aid, name, make_slug(name)))
    return redirect(f"/admin/g/{gid}")

@app.post("/admin/logout")
def logout():
    session.clear()
    return redirect("/")

# ---------- GROUP CONTROL ----------
CONTROL = STYLE + """
<a href="/admin/dashboard">&larr; My groups</a>
<h2>""" + LOGO + """{{ g.name }}</h2>
<p>Join link: <b>{{ link }}</b></p>""" + SHAREBOX + """
<p><img src="/q/{{ g.slug }}/qr.svg" alt="QR code" width="200" height="200"><br>
<a href="/q/{{ g.slug }}/qr.svg" target="_blank">Open QR full size</a> &nbsp;|&nbsp;
<a href="/q/{{ g.slug }}/display" target="_blank">Open display screen</a></p>
<details><summary><b>Logo / picture</b></summary>
<form method="post" action="/admin/g/{{ g.id }}/logo">
 <input type="hidden" name="logo_data" id="logo_data">
 <p><input type="file" id="logoFile" accept="image/*"></p>
 <img id="preview" alt="" style="display:none;width:96px;height:96px;border-radius:50%;object-fit:cover">
 <p><button id="saveLogo" disabled>Save logo</button></p>
</form>
{% if g.logo_v %}<form method="post" action="/admin/g/{{ g.id }}/logo">
 <input type="hidden" name="remove" value="1"><button>Remove logo</button></form>{% endif %}
</details>
<script>
document.getElementById('logoFile').onchange=function(e){
 var f=e.target.files[0];if(!f)return;
 var img=new Image(),url=URL.createObjectURL(f);
 img.onload=function(){
  var S=256,c=document.createElement('canvas');c.width=c.height=S;
  var x=c.getContext('2d'),s=Math.min(img.width,img.height);
  x.fillStyle='#fff';x.fillRect(0,0,S,S);
  x.drawImage(img,(img.width-s)/2,(img.height-s)/2,s,s,0,0,S,S);
  var d=c.toDataURL('image/jpeg',0.85);
  document.getElementById('logo_data').value=d;
  var p=document.getElementById('preview');p.src=d;p.style.display='inline';
  document.getElementById('saveLogo').disabled=false;URL.revokeObjectURL(url);
 };
 img.src=url;
};
</script>
<p style="font-size:1.4em">Now serving: <b>{{ now or '-' }}</b> |
   Waiting: <b>{{ waiting }}</b> | Served: <b>{{ served }}</b></p>
<form method="post" action="/admin/g/{{ g.id }}/next">
  <button style="font-size:1.6em;padding:12px 24px">Call next &#9654;</button></form>
{% for p in people if p.status == 'calling' %}
<div style="border:3px solid #c90;padding:12px;margin:12px 0;font-size:1.3em">
 Calling <b>No. {{ p.number }}</b>. Ask the person to state their name. Expected:
 <b>{{ p.first_name }} {{ p.surname }}</b>
 <form method="post" action="/admin/g/{{ g.id }}/skip/{{ p.number }}" style="display:inline">
  <button>No-show / wrong person</button></form></div>
{% endfor %}
<table border="1" cellpadding="8" style="border-collapse:collapse;margin-top:12px">
<tr style="background:#eee"><th>No.</th><th>Name</th><th>Status</th><th>Action</th></tr>
{% for p in people %}
<tr {% if p.status=='calling' %}style="background:#ffe9a8"{% endif %}>
 <td>{{ p.number }}</td><td>{{ p.first_name }} {{ p.surname }}</td><td>{{ p.status }}</td>
 <td>
 {% if p.status in ('waiting','skipped') %}
 <form method="post" action="/admin/g/{{ g.id }}/call/{{ p.number }}" style="display:inline"><button>Call this</button></form>
 {% endif %}
 <form method="post" action="/admin/g/{{ g.id }}/remove/{{ p.number }}" style="display:inline"
   onsubmit="return confirm('Delete?')"><button>Delete &#10006;</button></form>
 </td></tr>
{% endfor %}</table><br>
<form method="post" action="/admin/g/{{ g.id }}/reset" onsubmit="return confirm('Clear all and restart at 1?')">
 <button>Reset queue (new day)</button></form><br>
<form method="post" action="/admin/g/{{ g.id }}/delete" onsubmit="return confirm('Delete this whole group?')">
 <button>Delete this group</button></form>
"""

@app.route("/admin/g/<int:gid>")
def control(gid):
    with db() as c:
        g = my_group(c, gid)
        if not g: return redirect("/admin")
        people = c.execute("SELECT * FROM queue WHERE group_id=? ORDER BY number", (gid,)).fetchall()
        now = now_serving(c, gid)
    waiting = sum(p["status"] == "waiting" for p in people)
    served = sum(p["status"] == "served" for p in people)
    return render_template_string(CONTROL, g=g, people=people, now=now, waiting=waiting,
                                  served=served, link=request.host_url + f"q/{g['slug']}")

def admin_action(gid, fn):
    with db() as c:
        if not my_group(c, gid): return redirect("/admin")
        fn(c)
    notify_group(gid)
    return redirect(f"/admin/g/{gid}")

@app.post("/admin/g/<int:gid>/next")
def nxt(gid):
    def f(c):
        c.execute("UPDATE queue SET status='served' WHERE group_id=? AND status='calling'", (gid,))
        r = c.execute("SELECT number FROM queue WHERE group_id=? AND status='waiting' "
                      "ORDER BY number LIMIT 1", (gid,)).fetchone()
        if r: c.execute("UPDATE queue SET status='calling' WHERE group_id=? AND number=?", (gid, r["number"]))
    return admin_action(gid, f)

@app.post("/admin/g/<int:gid>/call/<int:n>")
def call(gid, n):
    def f(c):
        c.execute("UPDATE queue SET status='served' WHERE group_id=? AND status='calling'", (gid,))
        c.execute("UPDATE queue SET status='calling' WHERE group_id=? AND number=?", (gid, n))
    return admin_action(gid, f)

@app.post("/admin/g/<int:gid>/skip/<int:n>")
def skip(gid, n):
    return admin_action(gid, lambda c: c.execute(
        "UPDATE queue SET status='skipped' WHERE group_id=? AND number=?", (gid, n)))

@app.post("/admin/g/<int:gid>/remove/<int:n>")
def remove(gid, n):
    def f(c):
        c.execute("DELETE FROM queue WHERE group_id=? AND number=?", (gid, n))
        c.execute("DELETE FROM push_subs WHERE group_id=? AND number=?", (gid, n))
    return admin_action(gid, f)

@app.post("/admin/g/<int:gid>/reset")
def reset(gid):
    def f(c):
        c.execute("DELETE FROM queue WHERE group_id=?", (gid,))
        c.execute("DELETE FROM push_subs WHERE group_id=?", (gid,))
    return admin_action(gid, f)

@app.post("/admin/g/<int:gid>/logo")
def set_logo(gid):
    pre = "data:image/jpeg;base64,"
    with db() as c:
        if not my_group(c, gid): return redirect("/admin")
        if request.form.get("remove"):
            c.execute("UPDATE qgroups SET logo=NULL WHERE id=?", (gid,))
        else:
            d = request.form.get("logo_data", "")
            if d.startswith(pre) and len(d) < 400000:
                try:
                    base64.b64decode(d[len(pre):], validate=True)
                    c.execute("UPDATE qgroups SET logo=? WHERE id=?", (d[len(pre):], gid))
                except Exception:
                    pass
    return redirect(f"/admin/g/{gid}")

@app.post("/admin/g/<int:gid>/delete")
def delete_group(gid):
    with db() as c:
        if not my_group(c, gid): return redirect("/admin")
        c.execute("DELETE FROM queue WHERE group_id=?", (gid,))
        c.execute("DELETE FROM push_subs WHERE group_id=?", (gid,))
        c.execute("DELETE FROM qgroups WHERE id=?", (gid,))
    return redirect("/admin/dashboard")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
