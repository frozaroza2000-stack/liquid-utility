import os
import re
import sys
import json
import time
import uuid
import glob
import hashlib
import secrets
import sqlite3
import threading
import subprocess
from functools import wraps
from urllib.parse import urlparse, quote
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError
from flask import (Flask, render_template, request, jsonify, send_file,
                   send_from_directory, abort, g, redirect)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.exceptions import HTTPException

# ----------------------------------------------------------------------------
# Setup
# ----------------------------------------------------------------------------
app = Flask(__name__)
# Essential for running behind cloudflared (trycloudflare.com) reverse proxy
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "temp_downloads")
# Persistent data (database + uploaded images). Survives restarts. BACK THIS FOLDER UP.
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
DB_PATH = os.path.join(DATA_DIR, "forum.db")
for d in (DOWNLOAD_DIR, UPLOAD_DIR):
    os.makedirs(d, exist_ok=True)

MAX_UPLOAD = 20 * 1024 * 1024                      # 20MB image limit
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD + 512 * 1024   # + room for form fields

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "Jacky_Pecky")
ADMIN_LC = ADMIN_USERNAME.lower()
COOKIE = "liquid_session"
SESSION_SECONDS = 30 * 24 * 3600

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")


def now() -> int:
    return int(time.time())


# ----------------------------------------------------------------------------
# Database (SQLite, stored on disk -> persistent)
# ----------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL,
  username_lc TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  body TEXT NOT NULL DEFAULT '',
  image TEXT,
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS votes(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  value INTEGER NOT NULL,
  PRIMARY KEY(user_id, post_id));
CREATE TABLE IF NOT EXISTS comments(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  body TEXT NOT NULL,
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS reports(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  reason TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  PRIMARY KEY(user_id, post_id));
CREATE INDEX IF NOT EXISTS idx_comments_post ON comments(post_id, id);
"""


def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL")   # safe against crashes / sudden Termux kills
    con.executescript(SCHEMA)
    cols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
    if "role" not in cols:   # upgrade a database created before moderators existed
        con.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'")
    con.commit()
    con.close()


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


init_db()

# ----------------------------------------------------------------------------
# Auth helpers
# ----------------------------------------------------------------------------
PW_METHOD = "pbkdf2:sha256:600000"
DUMMY_HASH = generate_password_hash("dummy-password", method=PW_METHOD)  # equalises login timing


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def role_of(username_lc, role):
    if username_lc == ADMIN_LC:
        return "admin"
    return "mod" if role == "mod" else "user"


def make_user(uid, username, username_lc, role):
    r = role_of(username_lc, role)
    return {"id": uid, "username": username, "is_admin": r == "admin", "is_mod": r == "mod",
            "can_moderate": r in ("admin", "mod")}


def current_user():
    if "user" in g:
        return g.user
    g.user = None
    token = request.cookies.get(COOKIE, "")
    if re.fullmatch(r"[A-Za-z0-9_\-]{20,80}", token):
        row = get_db().execute(
            "SELECT u.id, u.username, u.username_lc, u.role FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash=? AND s.expires_at>?",
            (sha(token), now())).fetchone()
        if row:
            g.user = make_user(row["id"], row["username"], row["username_lc"], row["role"])
    return g.user


def admin_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        u = current_user()
        if not u:
            return jsonify({"error": "Please sign in first."}), 401
        if not u["is_admin"]:
            return jsonify({"error": "Admins only."}), 403
        return fn(*a, **kw)
    return wrapper


def login_required(fn):
    @wraps(fn)
    def wrapper(*a, **kw):
        if not current_user():
            return jsonify({"error": "Please sign in first."}), 401
        return fn(*a, **kw)
    return wrapper


def start_session(resp, user_id):
    token = secrets.token_urlsafe(32)
    db = get_db()
    with db:
        db.execute("DELETE FROM sessions WHERE expires_at<?", (now(),))
        db.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)",
                   (sha(token), user_id, now() + SESSION_SECONDS))
    resp.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                    samesite="Lax", secure=request.is_secure, path="/")
    return resp


_attempts = {}
_attempts_lock = threading.Lock()


def rate_limited(key: str, limit: int, window: int) -> bool:
    t = time.time()
    with _attempts_lock:
        if len(_attempts) > 5000:
            _attempts.clear()
        q = [x for x in _attempts.get(key, []) if t - x < window]
        hit = len(q) >= limit
        if not hit:
            q.append(t)
        _attempts[key] = q
        return hit


def clean(s) -> str:
    return str(s or "").replace("\x00", "").strip()


# ----------------------------------------------------------------------------
# Security hooks
# ----------------------------------------------------------------------------
@app.before_request
def origin_guard():
    # Blocks cross-site form posts (CSRF) on top of SameSite=Lax cookies
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            abort(403)


@app.after_request
def headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ----------------------------------------------------------------------------
# Error pages (invalid URLs etc.)
# ----------------------------------------------------------------------------
ERRORS = {
    400: ("Bad request", "That request didn't look right."),
    403: ("Access blocked", "You don't have permission to do that."),
    404: ("Page not found", "This page doesn't exist. The link may be mistyped or the page was removed."),
    405: ("Wrong method", "This address doesn't accept that kind of request."),
    413: ("File too large", "That upload is bigger than the 20MB limit."),
    429: ("Slow down", "Too many requests. Wait a moment and try again."),
    500: ("Server hiccup", "Something broke on our side. Try again in a moment."),
}


def render_error(code: int):
    title, message = ERRORS.get(code, ("Something went wrong", "An unexpected error occurred."))
    if request.path.startswith("/api/"):
        return jsonify({"error": message}), code
    path = request.path if len(request.path) <= 80 else request.path[:77] + "..."
    return render_template("error.html", code=code, title=title, message=message, path=path), code


@app.errorhandler(HTTPException)
def on_http_error(e):
    return render_error(e.code or 500)


@app.errorhandler(Exception)
def on_error(e):
    app.logger.exception(e)
    return render_error(500)


# ----------------------------------------------------------------------------
# Pages
# ----------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/downloader")
def downloader():
    return render_template("downloader.html")


@app.route("/tetris")
@app.route("/tetris/play")
def tetris():
    autostart = request.path.endswith("/play")
    return render_template("tetris.html", autostart=autostart)


@app.route("/login")
@app.route("/register")
def auth_page():
    if current_user():
        return redirect("/forum")
    mode = "register" if request.path == "/register" else "login"
    return render_template("auth.html", mode=mode)


@app.route("/forum")
def forum():
    return render_template("forum.html")


# ----------------------------------------------------------------------------
# Account API
# ----------------------------------------------------------------------------
def public_user(u):
    return {"username": u["username"], "is_admin": u["is_admin"], "is_mod": u["is_mod"]} if u else None


@app.get("/api/me")
def api_me():
    return jsonify({"user": public_user(current_user())})


@app.post("/api/register")
def api_register():
    if rate_limited("reg:" + (request.remote_addr or "?"), 5, 600):
        return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
    data = request.get_json(silent=True) or {}
    username = clean(data.get("username"))
    password = str(data.get("password") or "")
    if not USERNAME_RE.match(username):
        return jsonify({"error": "Username must be 3-20 characters: letters, numbers, underscore."}), 400
    if not 8 <= len(password) <= 128:
        return jsonify({"error": "Password must be 8-128 characters."}), 400
    db = get_db()
    try:
        with db:
            cur = db.execute(
                "INSERT INTO users(username,username_lc,password_hash,created_at) VALUES(?,?,?,?)",
                (username, username.lower(), generate_password_hash(password, method=PW_METHOD), now()))
    except sqlite3.IntegrityError:
        return jsonify({"error": "That username is already taken."}), 409
    user = make_user(cur.lastrowid, username, username.lower(), "user")
    return start_session(jsonify({"ok": True, "user": public_user(user)}), cur.lastrowid)


@app.post("/api/login")
def api_login():
    if rate_limited("login:" + (request.remote_addr or "?"), 10, 300):
        return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
    data = request.get_json(silent=True) or {}
    username = clean(data.get("username"))
    password = str(data.get("password") or "")
    row = get_db().execute("SELECT * FROM users WHERE username_lc=?", (username.lower(),)).fetchone()
    ok = check_password_hash(row["password_hash"] if row else DUMMY_HASH, password)
    if not (row and ok):
        return jsonify({"error": "Wrong username or password."}), 401
    user = make_user(row["id"], row["username"], row["username_lc"], row["role"])
    return start_session(jsonify({"ok": True, "user": public_user(user)}), row["id"])


@app.post("/api/logout")
def api_logout():
    token = request.cookies.get(COOKIE, "")
    if token:
        db = get_db()
        with db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (sha(token),))
    resp = jsonify({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


# ----------------------------------------------------------------------------
# Forum API
# ----------------------------------------------------------------------------
def sniff_image(b: bytes):
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if b[:3] == b"\xff\xd8\xff":
        return "jpg"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp"
    return None


def query_posts(db, user, before=None, post_id=None, limit=10):
    uid = user["id"] if user else 0
    can_mod = bool(user and user["can_moderate"])
    if post_id is not None:
        where, wargs = "p.id=?", [post_id]
    elif before:
        where, wargs = "p.id<?", [before]
    else:
        where, wargs = "1=1", []
    rows = db.execute(f"""
        SELECT p.id, p.title, p.body, p.image, p.created_at, p.user_id, u.username, u.username_lc, u.role,
          (SELECT COALESCE(SUM(value=1),0)  FROM votes WHERE post_id=p.id) AS likes,
          (SELECT COALESCE(SUM(value=-1),0) FROM votes WHERE post_id=p.id) AS dislikes,
          (SELECT COUNT(*) FROM comments WHERE post_id=p.id) AS comments,
          (SELECT COUNT(*) FROM reports  WHERE post_id=p.id) AS reports,
          (SELECT value FROM votes WHERE post_id=p.id AND user_id=?) AS my_vote,
          (SELECT 1 FROM reports WHERE post_id=p.id AND user_id=?) AS my_report,
          (SELECT group_concat(ru.username || ': ' || COALESCE(NULLIF(r.reason,''),'(no reason)'), char(10))
             FROM reports r JOIN users ru ON ru.id=r.user_id WHERE r.post_id=p.id) AS notes
        FROM posts p JOIN users u ON u.id=p.user_id
        WHERE {where} ORDER BY p.id DESC LIMIT ?""", [uid, uid] + wargs + [limit]).fetchall()
    out = []
    for r in rows:
        out.append({
            "id": r["id"], "title": r["title"], "body": r["body"],
            "image": f"/uploads/{r['image']}" if r["image"] else None,
            "created_at": r["created_at"], "author": r["username"],
            "author_role": role_of(r["username_lc"], r["role"]),
            "likes": r["likes"], "dislikes": r["dislikes"], "comments": r["comments"],
            "my_vote": r["my_vote"] or 0, "my_report": bool(r["my_report"]),
            "can_delete": bool(user and (can_mod or r["user_id"] == uid)),
            "reports": r["reports"] if can_mod else None,
            "report_notes": r["notes"] if can_mod else None,
        })
    return out


@app.get("/api/posts")
def api_posts():
    before = request.args.get("before", type=int)
    limit = min(max(request.args.get("limit", 10, type=int), 1), 25)
    return jsonify({"posts": query_posts(get_db(), current_user(), before=before, limit=limit)})


@app.post("/api/posts")
@login_required
def api_create_post():
    user, db = current_user(), get_db()
    if rate_limited(f"post:{user['id']}", 5, 60):
        return jsonify({"error": "You're posting too fast. Wait a minute."}), 429
    title = clean(request.form.get("title"))
    body = clean(request.form.get("body"))
    if not title or len(title) > 120:
        return jsonify({"error": "Title is required (max 120 characters)."}), 400
    if len(body) > 5000:
        return jsonify({"error": "Description is too long (max 5000 characters)."}), 400

    filename = None
    f = request.files.get("image")
    if f and f.filename:
        data = f.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            return jsonify({"error": "Image is bigger than 20MB."}), 413
        ext = sniff_image(data)
        if not ext:
            return jsonify({"error": "Only PNG, JPG, GIF or WEBP images are allowed."}), 400
        filename = f"{uuid.uuid4().hex}.{ext}"
        with open(os.path.join(UPLOAD_DIR, filename), "wb") as out:
            out.write(data)
    try:
        with db:
            cur = db.execute("INSERT INTO posts(user_id,title,body,image,created_at) VALUES(?,?,?,?,?)",
                             (user["id"], title, body, filename, now()))
    except Exception:
        if filename:
            try:
                os.remove(os.path.join(UPLOAD_DIR, filename))
            except OSError:
                pass
        raise
    return jsonify(query_posts(db, user, post_id=cur.lastrowid)[0]), 201


@app.delete("/api/posts/<int:pid>")
@login_required
def api_delete_post(pid):
    user, db = current_user(), get_db()
    row = db.execute("SELECT user_id, image FROM posts WHERE id=?", (pid,)).fetchone()
    if not row:
        return jsonify({"error": "Post not found."}), 404
    if not (user["can_moderate"] or row["user_id"] == user["id"]):
        return jsonify({"error": "You can't delete this post."}), 403
    with db:
        db.execute("DELETE FROM posts WHERE id=?", (pid,))   # votes/comments/reports cascade
    if row["image"]:
        try:
            os.remove(os.path.join(UPLOAD_DIR, row["image"]))
        except OSError:
            pass
    return jsonify({"ok": True})


@app.post("/api/posts/<int:pid>/vote")
@login_required
def api_vote(pid):
    user, db = current_user(), get_db()
    v = (request.get_json(silent=True) or {}).get("value")
    if isinstance(v, bool) or v not in (1, -1):
        return jsonify({"error": "Invalid vote."}), 400
    if not db.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone():
        return jsonify({"error": "Post not found."}), 404
    cur = db.execute("SELECT value FROM votes WHERE user_id=? AND post_id=?", (user["id"], pid)).fetchone()
    with db:
        if cur and cur["value"] == v:       # clicking the same button again removes the vote
            db.execute("DELETE FROM votes WHERE user_id=? AND post_id=?", (user["id"], pid))
        elif cur:
            db.execute("UPDATE votes SET value=? WHERE user_id=? AND post_id=?", (v, user["id"], pid))
        else:
            db.execute("INSERT INTO votes(user_id,post_id,value) VALUES(?,?,?)", (user["id"], pid, v))
    p = query_posts(db, user, post_id=pid)[0]
    return jsonify({"likes": p["likes"], "dislikes": p["dislikes"], "my_vote": p["my_vote"]})


def comment_json(r, user):
    return {"id": r["id"], "author": r["username"], "author_role": role_of(r["username_lc"], r["role"]),
            "body": r["body"], "created_at": r["created_at"],
            "can_delete": bool(user and (user["can_moderate"] or user["id"] == r["user_id"]))}


@app.get("/api/posts/<int:pid>/comments")
def api_comments(pid):
    user = current_user()
    rows = get_db().execute(
        "SELECT c.id,c.body,c.created_at,c.user_id,u.username,u.username_lc,u.role FROM comments c "
        "JOIN users u ON u.id=c.user_id WHERE c.post_id=? ORDER BY c.id LIMIT 300", (pid,)).fetchall()
    return jsonify({"comments": [comment_json(r, user) for r in rows]})


@app.post("/api/posts/<int:pid>/comments")
@login_required
def api_add_comment(pid):
    user, db = current_user(), get_db()
    if rate_limited(f"cmt:{user['id']}", 10, 60):
        return jsonify({"error": "You're commenting too fast. Wait a moment."}), 429
    body = clean((request.get_json(silent=True) or {}).get("body"))
    if not body or len(body) > 1000:
        return jsonify({"error": "Comment must be 1-1000 characters."}), 400
    if not db.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone():
        return jsonify({"error": "Post not found."}), 404
    with db:
        cur = db.execute("INSERT INTO comments(post_id,user_id,body,created_at) VALUES(?,?,?,?)",
                         (pid, user["id"], body, now()))
    r = db.execute("SELECT c.id,c.body,c.created_at,c.user_id,u.username,u.username_lc,u.role FROM comments c "
                   "JOIN users u ON u.id=c.user_id WHERE c.id=?", (cur.lastrowid,)).fetchone()
    return jsonify(comment_json(r, user)), 201


@app.delete("/api/comments/<int:cid>")
@login_required
def api_delete_comment(cid):
    user, db = current_user(), get_db()
    row = db.execute("SELECT user_id FROM comments WHERE id=?", (cid,)).fetchone()
    if not row:
        return jsonify({"error": "Comment not found."}), 404
    if not (user["can_moderate"] or row["user_id"] == user["id"]):
        return jsonify({"error": "You can't delete this comment."}), 403
    with db:
        db.execute("DELETE FROM comments WHERE id=?", (cid,))
    return jsonify({"ok": True})


@app.post("/api/posts/<int:pid>/report")
@login_required
def api_report(pid):
    user, db = current_user(), get_db()
    if rate_limited(f"rep:{user['id']}", 10, 600):
        return jsonify({"error": "Too many reports. Try again later."}), 429
    reason = clean((request.get_json(silent=True) or {}).get("reason"))[:200]
    row = db.execute("SELECT user_id FROM posts WHERE id=?", (pid,)).fetchone()
    if not row:
        return jsonify({"error": "Post not found."}), 404
    if row["user_id"] == user["id"]:
        return jsonify({"error": "You can't report your own post."}), 400
    with db:
        db.execute("INSERT OR IGNORE INTO reports(user_id,post_id,reason,created_at) VALUES(?,?,?,?)",
                   (user["id"], pid, reason, now()))
    return jsonify({"ok": True})


@app.get("/api/mods")
@admin_required
def api_mods():
    rows = get_db().execute("SELECT username FROM users WHERE role='mod' ORDER BY username_lc").fetchall()
    return jsonify({"mods": [r["username"] for r in rows if r["username"].lower() != ADMIN_LC]})


@app.post("/api/users/role")
@admin_required
def api_set_role():
    data = request.get_json(silent=True) or {}
    username = clean(data.get("username"))
    role = data.get("role")
    if role not in ("mod", "user"):
        return jsonify({"error": "Invalid role."}), 400
    if username.lower() == ADMIN_LC:
        return jsonify({"error": "The admin's role can't be changed."}), 400
    db = get_db()
    row = db.execute("SELECT id, username FROM users WHERE username_lc=?", (username.lower(),)).fetchone()
    if not row:
        return jsonify({"error": f"No user named {username[:20]!r}."}), 404
    with db:
        db.execute("UPDATE users SET role=? WHERE id=?", (role, row["id"]))
    return jsonify({"ok": True, "username": row["username"], "role": role})


@app.route("/uploads/<name>")
def uploaded_image(name):
    if not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|gif|webp)", name):
        abort(404)
    return send_from_directory(UPLOAD_DIR, name, max_age=30 * 24 * 3600)


# ----------------------------------------------------------------------------
# Media downloader
# ----------------------------------------------------------------------------
file_registry = {}
registry_lock = threading.Lock()
update_lock = threading.Lock()
download_slots = threading.BoundedSemaphore(2)   # a phone can't handle many parallel yt-dlp jobs

# Strict domain whitelist to prevent SSRF, local file access, or command injection
ALLOWED_DOMAINS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com",
    "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "open.spotify.com", "spotify.com"
}
VIDEO_HEIGHT = {"HD": 1080, "MD": 720, "SD": 480}
AUDIO_BITRATES = {"320K", "256K", "192K", "128K"}

# Remove leftovers from a previous run
for _f in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):
    try:
        os.remove(_f)
    except OSError:
        pass


def get_installed_ytdlp_version():
    try:
        res = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"], capture_output=True,
                             text=True, timeout=15, check=True)
        return res.stdout.strip() or None
    except Exception:
        return None


def get_latest_pypi_ytdlp_version():
    req = Request("https://pypi.org/pypi/yt-dlp/json", headers={"User-Agent": "liquid-utility-suite/1.0"})
    try:
        with urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            return str(payload.get("info", {}).get("version", "")).strip() or None
    except (URLError, HTTPError, TimeoutError, ValueError, OSError):
        return None


def check_and_update_ytdlp(use_pre=False):
    with update_lock:
        installed = get_installed_ytdlp_version()
        latest = get_latest_pypi_ytdlp_version()
        if not use_pre and latest and installed == latest:
            return {"status": "up_to_date", "version": installed}
        pip_cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-U"]
        if use_pre:
            pip_cmd.append("--pre")
        pip_cmd.append("yt-dlp")
        try:
            proc = subprocess.run(pip_cmd, capture_output=True, text=True, timeout=240, check=True)
            return {"status": "updated", "previous_version": installed,
                    "version": get_installed_ytdlp_version(),
                    "output_tail": (proc.stdout or "").splitlines()[-1] if proc.stdout else ""}
        except Exception as exc:
            return {"status": "update_failed", "installed": installed, "latest": latest,
                    "error": str(exc)[:200]}


def is_safe_url(url: str) -> bool:
    if not url or len(url) > 500:
        return False
    if re.search(r'[\s\x00-\x1f\\\'"]', url):
        return False
    try:
        parsed = urlparse(url)
        return parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() in ALLOWED_DOMAINS
    except Exception:
        return False


def spotify_title(url: str):
    """Spotify URLs only contain an ID, so ask Spotify's public oEmbed endpoint for the track name."""
    req = Request("https://open.spotify.com/oembed?url=" + quote(url, safe=""),
                  headers={"User-Agent": "liquid-utility-suite/1.0"})
    try:
        with urlopen(req, timeout=10) as resp:
            title = str(json.loads(resp.read().decode("utf-8")).get("title", "")).strip()
            return title[:150] or None
    except Exception:
        return None


def purge(file_id: str):
    for p in glob.glob(os.path.join(DOWNLOAD_DIR, file_id + "*")):
        try:
            os.remove(p)
        except OSError:
            pass


def cleanup_worker():
    """Deletes downloads untouched for 60 seconds."""
    while True:
        time.sleep(5)
        t = time.time()
        expired = []
        with registry_lock:
            for fid, info in list(file_registry.items()):
                if t - info["timestamp"] >= 60:
                    expired.append(fid)
                    del file_registry[fid]
        for fid in expired:
            purge(fid)


threading.Thread(target=cleanup_worker, daemon=True).start()


@app.route("/api/ytdlp-status")
def api_ytdlp_status():
    user = current_user()
    if not (user and user["is_admin"]):      # updating runs pip on your phone: admin only
        abort(403)
    update = request.args.get("update", "").lower() in ("1", "true", "yes")
    use_pre = request.args.get("pre", "").lower() in ("1", "true", "yes")
    if update or use_pre:
        return jsonify(check_and_update_ytdlp(use_pre=use_pre))
    return jsonify({"status": "checked", "installed": get_installed_ytdlp_version(),
                    "latest": get_latest_pypi_ytdlp_version()})


@app.route("/api/download", methods=["POST"])
def api_download():
    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    fmt = str(data.get("format", "mp4")).lower()
    quality = str(data.get("quality", "")).upper()

    if not is_safe_url(url):
        return jsonify({"error": "Invalid or unsupported URL. Please enter a valid YouTube, TikTok, or Spotify link."}), 400
    if fmt not in ("mp3", "mp4", "wav"):
        return jsonify({"error": "Invalid format selected."}), 400

    target_url = url
    is_spotify = (urlparse(url).hostname or "").lower().endswith("spotify.com")
    if is_spotify:
        title = spotify_title(url)
        if not title:
            return jsonify({"error": "Could not read the Spotify track name. Check the link."}), 400
        target_url = f"ytsearch1:{title} audio"
        if fmt == "mp4":
            fmt = "mp3"

    if not download_slots.acquire(blocking=False):
        return jsonify({"error": "Server is busy with other downloads. Try again in a minute."}), 429

    file_id = uuid.uuid4().hex
    cmd = [sys.executable, "-m", "yt_dlp", "-4", "--no-playlist", "--no-exec", "--restrict-filenames",
           "--retries", "3", "-o", os.path.join(DOWNLOAD_DIR, f"{file_id}.%(ext)s")]
    if fmt in ("mp3", "wav"):
        cmd += ["-x", "--audio-format", fmt, "-f", "bestaudio/best"]
        if fmt == "mp3" and quality in AUDIO_BITRATES:
            cmd += ["--audio-quality", quality]
    else:
        h = VIDEO_HEIGHT.get(quality, 1080)
        cmd += ["-f", f"bv*[height<={h}]+ba/b[height<={h}]/b", "--merge-output-format", "mp4"]
    cmd.append(target_url)

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=180)
    except FileNotFoundError:
        purge(file_id)
        return jsonify({"error": "yt-dlp or Python is not installed on the server."}), 500
    except subprocess.TimeoutExpired:
        purge(file_id)
        return jsonify({"error": "Download timed out. Try a shorter video."}), 504
    except subprocess.CalledProcessError as exc:
        purge(file_id)
        lines = [l.strip() for l in (exc.stderr or "").splitlines() if l.strip()]
        important = next((l for l in reversed(lines) if l.startswith("ERROR:")),
                         lines[-1] if lines else "Failed to fetch media.")
        return jsonify({"error": important[:240]}), 400
    finally:
        download_slots.release()

    found = glob.glob(os.path.join(DOWNLOAD_DIR, file_id + ".*"))
    if not found:
        return jsonify({"error": "File processing failed."}), 500
    ext = os.path.splitext(found[0])[1].lstrip(".") or fmt
    with registry_lock:
        file_registry[file_id] = {"path": found[0], "timestamp": time.time(),
                                  "filename": f"liquid_media.{ext}"}
    return jsonify({"file_id": file_id, "download_url": f"/api/file/{file_id}", "expires_in": 60})


@app.route("/api/file/<file_id>")
def serve_file(file_id):
    if not re.fullmatch(r"[a-f0-9]{32}", file_id):
        abort(400)
    with registry_lock:
        info = file_registry.get(file_id)
        if not info or not os.path.exists(info["path"]):
            return jsonify({"error": "File expired and was automatically deleted to save space."}), 404
        info["timestamp"] = time.time()    # re-downloading resets the 60s timer
        path, name = info["path"], info["filename"]
    return send_file(path, as_attachment=True, download_name=name)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="127.0.0.1", port=port, threaded=True)
