import os, re, secrets, sqlite3
from flask import Flask, request, render_template_string, session, redirect, jsonify, abort
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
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
    ]
    with db() as c:
        for s in stmts: c.execute(s)
init_db()

# ---------- helpers ----------
def group_by_slug(c, slug):
    g = c.execute("SELECT * FROM qgroups WHERE slug=?", (slug,)).fetchone()
    if not g: abort(404)
    return g

def my_group(c, gid):
    aid = session.get("admin_id")
    if not aid: return None
    return c.execute("SELECT * FROM qgroups WHERE id=? AND admin_id=?", (gid, aid)).fetchone()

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

HEAD = ("<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<meta name='theme-color' content='#0a9f6e'>"
        "<link rel='icon' type='image/png' href='/static/favicon.png'>"
        "<link rel='apple-touch-icon' href='/static/apple-touch-icon.png'>"
        "<link rel='manifest' href='/static/manifest.json'>")
STYLE = HEAD + "<body style='font-family:sans-serif;max-width:700px;margin:20px auto;padding:0 12px'>"

# ---------- PUBLIC ----------
HOME = STYLE + """
<h1>Virtual Queue</h1>
<p>Join a queue from anywhere. Wait wherever you like and come when your number is near.</p>
<h3>Available queues</h3>
{% for g in groups %}<p><a style="font-size:1.3em" href="/q/{{ g.slug }}">{{ g.name }}</a></p>
{% else %}<p>No queues yet.</p>{% endfor %}
<hr><a href="/admin">Organisation login / create a queue</a>
"""

@app.route("/")
def home():
    with db() as c:
        groups = c.execute("SELECT name, slug FROM qgroups ORDER BY name").fetchall()
    return render_template_string(HOME, groups=groups)

JOIN = STYLE + """
<h2>{{ g.name }}</h2>
<p>Now serving: <b>{{ now or '-' }}</b></p>
<form method="post">
  <input name="first_name" placeholder="First Name" maxlength="50" required><br><br>
  <input name="surname" placeholder="Surname" maxlength="50" required><br><br>
  <button>Get my number</button>
</form>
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
        return render_template_string(JOIN, g=g, now=now_serving(c, g["id"]))

TICKET = STYLE + """
<div style="text-align:center">
<h3>{{ g.name }}</h3>
<h3>Your number</h3><div style="font-size:90px;font-weight:bold">{{ n }}</div>
<h3>Now serving</h3><div id="now" style="font-size:60px;color:#c00">-</div>
<p id="msg" style="font-size:1.4em"></p></div>
<script>
const NEAR={{ near }}, N={{ n }};
async function poll(){
 try{
  const d=await (await fetch('/q/{{ g.slug }}/api/status?n='+N)).json();
  document.getElementById('now').textContent=d.now_serving||'-';
  let m='';
  if(d.my_status==='calling'){m='ðŸ”” Your turn! Go to the counter and confirm your name and surname.';
    document.body.style.background='#d4edda';
    if(!window.c){window.c=1;navigator.vibrate&&navigator.vibrate([500,200,500,200,500]);}}
  else if(d.my_status==='served') m='âœ… Done. Thank you!';
  else if(d.my_status==='skipped') m='You were skipped. Please see the staff.';
  else if(d.ahead<=NEAR){m='âš ï¸ Almost your turn. Start heading to the office ('+d.ahead+' ahead).';
    document.body.style.background='#fff3cd';
    if(!window.w){window.w=1;navigator.vibrate&&navigator.vibrate([300,100,300]);}}
  else m=d.ahead+' people ahead of you. You are free to move around.';
  document.getElementById('msg').textContent=m;
 }catch(e){}
}
poll();setInterval(poll,3000);
</script>
"""

@app.route("/q/<slug>/ticket/<int:n>")
def ticket(slug, n):
    with db() as c:
        g = group_by_slug(c, slug)
        if not c.execute("SELECT 1 FROM queue WHERE group_id=? AND number=?", (g["id"], n)).fetchone():
            return redirect(f"/q/{slug}")
    return render_template_string(TICKET, g=g, n=n, near=NEAR)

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

DISPLAY = HEAD + """
<body style="background:#111;color:#fff;font-family:sans-serif;text-align:center;margin:0;padding-top:6vh">
<div style="font-size:4vw">{{ g.name }}</div>
<div style="font-size:5vw">NOW SERVING</div>
<div id="now" style="font-size:25vw;font-weight:bold;color:#ffcc00">-</div>
<div style="font-size:2vw">Join at: {{ url }}</div>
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
<p><a style="font-size:1.3em" href="/admin/g/{{ g.id }}">{{ g.name }}</a>
 &nbsp;<small>/q/{{ g.slug }}</small></p>
{% else %}<p>You have no groups yet.</p>{% endfor %}
<h3>Create a group</h3>
<form method="post" action="/admin/create">
  <input name="name" placeholder="e.g. SARS Cape Town" maxlength="60" required>
  <button>Create</button></form><br>
<form method="post" action="/admin/logout"><button>Logout</button></form>
"""

@app.route("/admin/dashboard")
def dashboard():
    aid = session.get("admin_id")
    if not aid: return redirect("/admin")
    with db() as c:
        groups = c.execute("SELECT * FROM qgroups WHERE admin_id=? ORDER BY name", (aid,)).fetchall()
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
<a href="/admin/dashboard">â† My groups</a>
<h2>{{ g.name }}</h2>
<p>Share: <b>{{ base }}q/{{ g.slug }}</b> &nbsp;|&nbsp;
   <a href="/q/{{ g.slug }}/display" target="_blank">Open display screen</a></p>
<p style="font-size:1.4em">Now serving: <b>{{ now or '-' }}</b> |
   Waiting: <b>{{ waiting }}</b> | Served: <b>{{ served }}</b></p>
<form method="post" action="/admin/g/{{ g.id }}/next">
  <button style="font-size:1.6em;padding:12px 24px">Call next â–¶</button></form>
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
   onsubmit="return confirm('Delete?')"><button>Delete âœ–</button></form>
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
                                  served=served, base=request.host_url)

def admin_action(gid, fn):
    with db() as c:
        if not my_group(c, gid): return redirect("/admin")
        fn(c)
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
    return admin_action(gid, lambda c: c.execute(
        "DELETE FROM queue WHERE group_id=? AND number=?", (gid, n)))

@app.post("/admin/g/<int:gid>/reset")
def reset(gid):
    return admin_action(gid, lambda c: c.execute("DELETE FROM queue WHERE group_id=?", (gid,)))

@app.post("/admin/g/<int:gid>/delete")
def delete_group(gid):
    with db() as c:
        if not my_group(c, gid): return redirect("/admin")
        c.execute("DELETE FROM queue WHERE group_id=?", (gid,))
        c.execute("DELETE FROM qgroups WHERE id=?", (gid,))
    return redirect("/admin/dashboard")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
