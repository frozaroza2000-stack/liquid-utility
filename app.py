import os
import re
import sys
import json
import time
import uuid
import glob
import logging
import math
import hashlib
import secrets
import shutil
import sqlite3
import ipaddress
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

import studio

# ----------------------------------------------------------------------------
# Setup
# ----------------------------------------------------------------------------
app = Flask(__name__)
# Essential for running behind cloudflared (trycloudflare.com) reverse proxy
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "temp_downloads")
# Persistent data (database + uploads + IP salt). Survives restarts. BACK THIS FOLDER UP.
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
UPLOAD_TMP = os.path.join(DATA_DIR, "tmp_uploads")      # half-finished chunked uploads
DB_PATH = os.path.join(DATA_DIR, "forum.db")
for d in (DOWNLOAD_DIR, UPLOAD_DIR, UPLOAD_TMP):
    os.makedirs(d, exist_ok=True)
for _f in glob.glob(os.path.join(UPLOAD_TMP, "*")):      # leftovers from a previous run
    try:
        os.remove(_f)
    except OSError:
        pass
app.logger.setLevel(logging.INFO)

MAX_UPLOAD = 20 * 1024 * 1024                      # 20MB limit for images, GIFs and videos
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD + 512 * 1024

# FFmpeg studio limits (override with environment variables)
STUDIO_MAX_MB = int(os.environ.get("STUDIO_MAX_MB", "200"))          # biggest file a user may upload for conversion
STUDIO_MAX_UPLOAD = STUDIO_MAX_MB * 1024 * 1024
STUDIO_MAX_FILES = 5                                                # files per batch / active jobs per user
STUDIO_MAX_QUEUE = 10                                               # jobs waiting + running, whole server
STUDIO_CHUNK = 2 * 1024 * 1024
STUDIO_DIR = os.path.join(BASE_DIR, "temp_studio")

ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "Jacky_Pecky")
ADMIN_LC = ADMIN_USERNAME.lower()
CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "")      # shown on the Terms / Privacy pages if set
LEGAL_UPDATED = "December 1, 2026"
COOKIE = "liquid_session"
SESSION_SECONDS = 30 * 24 * 3600
COOLDOWN = 30                  # seconds between posts / between comments (staff are exempt)
GRACE_DAYS = 7                 # days before a requested account deletion becomes permanent

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
TAG_RE = re.compile(r"(?<![\w#])#(\w{1,30})")


def now() -> int:
    return int(time.time())


# ----------------------------------------------------------------------------
# Secret salt used to hash IP addresses (we never store raw IPs)
# ----------------------------------------------------------------------------
def load_ip_salt():
    path = os.path.join(DATA_DIR, "ip_salt.key")
    if os.path.exists(path):
        return open(path).read().strip()
    salt = secrets.token_hex(32)
    with open(path, "w") as f:
        f.write(salt)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return salt


IP_SALT = load_ip_salt()

# ----------------------------------------------------------------------------
# Database (SQLite on disk -> persistent)
# ----------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT NOT NULL,
  username_lc TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user',
  created_at INTEGER NOT NULL,
  suspended_until INTEGER NOT NULL DEFAULT 0,
  suspend_reason TEXT NOT NULL DEFAULT '',
  suspended_by TEXT NOT NULL DEFAULT '',
  last_ip TEXT NOT NULL DEFAULT '',
  delete_requested_at INTEGER NOT NULL DEFAULT 0);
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
  kind TEXT NOT NULL DEFAULT 'image',
  link TEXT NOT NULL DEFAULT '',
  edited_at INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS post_tags(
  post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
  tag TEXT NOT NULL,
  PRIMARY KEY(post_id, tag));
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
CREATE TABLE IF NOT EXISTS comment_reports(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  comment_id INTEGER NOT NULL REFERENCES comments(id) ON DELETE CASCADE,
  reason TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL,
  PRIMARY KEY(user_id, comment_id));
CREATE TABLE IF NOT EXISTS ip_bans(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ip_hash TEXT NOT NULL UNIQUE,
  username TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  by_user TEXT NOT NULL DEFAULT '',
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS user_actions(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  ts INTEGER NOT NULL,
  PRIMARY KEY(user_id, kind));
CREATE TABLE IF NOT EXISTS bug_reports(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  area TEXT NOT NULL DEFAULT 'Other',
  ua TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'open',
  created_at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS idx_bugs_status ON bug_reports(status, id);
CREATE INDEX IF NOT EXISTS idx_comments_post ON comments(post_id, id);
CREATE INDEX IF NOT EXISTS idx_votes_post ON votes(post_id);
CREATE INDEX IF NOT EXISTS idx_reports_post ON reports(post_id);
CREATE INDEX IF NOT EXISTS idx_creports_comment ON comment_reports(comment_id);
CREATE INDEX IF NOT EXISTS idx_tags_tag ON post_tags(tag, post_id);
CREATE INDEX IF NOT EXISTS idx_posts_user ON posts(user_id);
"""

MIGRATIONS = [   # columns added after the first release (upgrades old databases automatically)
    ("users", "role", "TEXT NOT NULL DEFAULT 'user'"),
    ("users", "suspended_until", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "suspend_reason", "TEXT NOT NULL DEFAULT ''"),
    ("users", "suspended_by", "TEXT NOT NULL DEFAULT ''"),
    ("users", "last_ip", "TEXT NOT NULL DEFAULT ''"),
    ("users", "delete_requested_at", "INTEGER NOT NULL DEFAULT 0"),
    ("posts", "kind", "TEXT NOT NULL DEFAULT 'image'"),
    ("posts", "link", "TEXT NOT NULL DEFAULT ''"),
    ("posts", "edited_at", "INTEGER NOT NULL DEFAULT 0"),
]


def extract_tags(*texts):
    tags = []
    for t in texts:
        for m in TAG_RE.findall(t or ""):
            m = m.lower()
            if m not in tags:
                tags.append(m)
    return tags[:10]


def set_tags(db, pid, title, body):
    db.execute("DELETE FROM post_tags WHERE post_id=?", (pid,))
    db.executemany("INSERT OR IGNORE INTO post_tags(post_id,tag) VALUES(?,?)",
                   [(pid, t) for t in extract_tags(title, body)])


def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL")   # safe against crashes / sudden Termux kills
    con.executescript(SCHEMA)
    for table, col, ddl in MIGRATIONS:
        if col not in [r[1] for r in con.execute(f"PRAGMA table_info({table})")]:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    if con.execute("PRAGMA user_version").fetchone()[0] < 2:     # one-time tag backfill
        for pid, title, body in con.execute("SELECT id,title,body FROM posts").fetchall():
            set_tags(con, pid, title, body)
        con.execute("PRAGMA user_version=2")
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
# Client IP (hashed, never stored raw) and rate limiting
# ----------------------------------------------------------------------------
def client_ip() -> str:
    if "ip" in g:
        return g.ip
    # The server only listens on 127.0.0.1, so the only caller is cloudflared,
    # which sets CF-Connecting-IP to the real visitor address.
    raw = (request.headers.get("CF-Connecting-IP") or request.remote_addr or "").strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        ip = ipaddress.ip_address("0.0.0.0")
    if ip.version == 6:
        ip = ip.ipv4_mapped or ipaddress.ip_network(f"{ip}/64", strict=False).network_address
    g.ip = str(ip)
    return g.ip


def ip_key() -> str:
    return hashlib.sha256((IP_SALT + client_ip()).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Request rate limiting (per visitor IP, token buckets: a burst is fine, a flood is not)
# Each tuple is (burst size, sustained requests per second). Tune these to taste.
# Set RATE_LIMIT_OFF=1 in the environment to disable (e.g. for load testing). The admin is never limited.
# ---------------------------------------------------------------------------
RATE_LIMIT_ON = os.environ.get("RATE_LIMIT_OFF", "") != "1"
RATE_ALL = (120, 12)            # every page + API call: normal browsing is 1-3/s, a page load bursts ~20
RATE_WRITE = (30, 2)            # POST / PUT / DELETE on top of RATE_ALL (posting, voting, commenting, reporting)
RATE_DOWNLOAD = (5, 1 / 60)     # media downloader: 5 quick ones, then 1 per minute
RATE_UPLOAD = (150, 25)         # chunked uploads (their own budget so big files aren't starved)
RATE_STATIC = (300, 60)         # css / js / images / uploaded media
PENALTY_STRIKES, PENALTY_WINDOW, PENALTY_SECONDS = 60, 30, 120   # 60 refusals in 30s -> blocked for 2 minutes

_buckets = {}          # (ip, bucket name) -> [tokens, last_time]
_strikes = {}          # ip -> recent refusal timestamps
_penalty = {}          # ip -> blocked until
_rl_lock = threading.Lock()
_rl_calls = 0


def rate_plan():
    p, m = request.path, request.method
    if p.startswith("/static/") or p.startswith("/uploads/"):
        return [("static",) + RATE_STATIC]
    if p.startswith("/api/upload/"):
        return [("upload",) + RATE_UPLOAD]
    plan = [("all",) + RATE_ALL]
    if p == "/api/download":
        plan.append(("download",) + RATE_DOWNLOAD)
    elif m in ("POST", "PUT", "PATCH", "DELETE"):
        plan.append(("write",) + RATE_WRITE)
    return plan


def rate_check(ip):
    """0 if the request is allowed, otherwise the number of seconds the visitor should wait."""
    global _rl_calls
    t = time.time()
    with _rl_lock:
        _rl_calls += 1
        if _rl_calls % 2000 == 0 or len(_buckets) > 20000:           # forget visitors who went quiet
            for k in [k for k, b in _buckets.items() if t - b[1] > 600]:
                del _buckets[k]
            for k in [k for k, v in _penalty.items() if v < t]:
                del _penalty[k]
            for k in [k for k, v in _strikes.items() if not v or t - v[-1] > PENALTY_WINDOW]:
                del _strikes[k]
        until = _penalty.get(ip, 0)
        if until > t:
            return until - t
        wait = 0.0
        for name, cap, rate in rate_plan():
            b = _buckets.setdefault((ip, name), [cap, t])
            tokens = min(cap, b[0] + (t - b[1]) * rate)
            b[1] = t
            if tokens >= 1:
                b[0] = tokens - 1
            else:
                b[0] = tokens
                wait = max(wait, (1 - tokens) / rate)
        if wait > 0:
            q = [x for x in _strikes.get(ip, []) if t - x < PENALTY_WINDOW] + [t]
            _strikes[ip] = q
            if len(q) >= PENALTY_STRIKES:
                _penalty[ip] = t + PENALTY_SECONDS
                _strikes.pop(ip, None)
                app.logger.warning("rate limit: temporarily blocked a visitor for %ss (flooding)", PENALTY_SECONDS)
        return wait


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


# ----------------------------------------------------------------------------
# Users, roles, suspensions
# ----------------------------------------------------------------------------
PW_METHOD = "pbkdf2:sha256:600000"
DUMMY_HASH = generate_password_hash("dummy-password", method=PW_METHOD)  # equalises login timing


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def role_of(username_lc, role):
    if username_lc == ADMIN_LC:
        return "admin"
    return "mod" if role == "mod" else "user"


def make_user(r):
    role = role_of(r["username_lc"], r["role"])
    sus = None
    if role != "admin":
        su = r["suspended_until"]
        if su == -1:
            sus = {"permanent": True, "until": None, "reason": r["suspend_reason"]}
        elif su > now():
            sus = {"permanent": False, "until": su, "reason": r["suspend_reason"]}
    return {"id": r["id"], "username": r["username"], "role": role,
            "is_admin": role == "admin", "is_mod": role == "mod",
            "can_moderate": role in ("admin", "mod"), "suspension": sus,
            "last_ip": r["last_ip"], "delete_at": r["delete_requested_at"]}


def suspension_text(s):
    base = "Your account is permanently suspended." if s["permanent"] else \
        "Your account is suspended until " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(s["until"])) + "."
    return base + (f" Reason: {s['reason']}" if s["reason"] else "")


def current_user():
    if "user" in g:
        return g.user
    g.user = None
    token = request.cookies.get(COOKIE, "")
    if re.fullmatch(r"[A-Za-z0-9_\-]{20,80}", token):
        row = get_db().execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash=? AND s.expires_at>?", (sha(token), now())).fetchone()
        if row:
            g.user = make_user(row)
    return g.user


def require(level="user"):
    """user = signed in | active = signed in and not suspended | staff = mod/admin | admin"""
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            u = current_user()
            if not u:
                return jsonify({"error": "Please sign in first."}), 401
            if level == "admin" and not u["is_admin"]:
                return jsonify({"error": "Admins only."}), 403
            if level == "staff" and not u["can_moderate"]:
                return jsonify({"error": "Moderators only."}), 403
            if level == "active" and u["suspension"]:
                return jsonify({"error": suspension_text(u["suspension"])}), 403
            k = ip_key()
            if u["last_ip"] != k:        # remember the (hashed) network of the last activity
                db = get_db()
                with db:
                    db.execute("UPDATE users SET last_ip=? WHERE id=?", (k, u["id"]))
                u["last_ip"] = k
            return fn(*a, **kw)
        return wrapper
    return deco


def start_session(resp, user_id):
    token = secrets.token_urlsafe(32)
    db = get_db()
    with db:
        db.execute("DELETE FROM sessions WHERE expires_at<?", (now(),))
        db.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)",
                   (sha(token), user_id, now() + SESSION_SECONDS))
        db.execute("UPDATE users SET last_ip=? WHERE id=?", (ip_key(), user_id))
    resp.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                    samesite="Lax", secure=request.is_secure, path="/")
    return resp


def clean(s) -> str:
    return str(s or "").replace("\x00", "").strip()


def cooldown_wait(db, user, kind):
    if user["can_moderate"]:
        return 0
    r = db.execute("SELECT ts FROM user_actions WHERE user_id=? AND kind=?", (user["id"], kind)).fetchone()
    return max(0, COOLDOWN - (now() - r["ts"])) if r else 0


def mark_action(db, user, kind):
    db.execute("INSERT INTO user_actions(user_id,kind,ts) VALUES(?,?,?) "
               "ON CONFLICT(user_id,kind) DO UPDATE SET ts=excluded.ts", (user["id"], kind, now()))


def cooldown_error(w, what):
    return jsonify({"error": f"Please wait {w}s before {what} again.", "retry_after": w}), 429


# ----------------------------------------------------------------------------
# Security hooks
# ----------------------------------------------------------------------------
def too_many(wait):
    retry = max(1, math.ceil(wait))
    msg = f"Too many requests. Please wait {retry}s and try again."
    if request.path.startswith("/api/"):
        resp = jsonify({"error": msg, "retry_after": retry})
        resp.status_code = 429
    else:
        resp = app.make_response(render_error(429, "Slow down", msg))
    resp.headers["Retry-After"] = str(retry)
    return resp


@app.before_request
def rate_guard():            # runs first, so a flood is refused before it touches the database
    if not RATE_LIMIT_ON:
        return
    wait = rate_check(client_ip())
    if wait <= 0:
        return
    u = current_user()       # only looked up when a request is being refused
    if u and u["is_admin"]:
        return
    return too_many(wait)


@app.before_request
def origin_guard():
    # Blocks cross-site form posts (CSRF) on top of SameSite=Lax cookies
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            abort(403)


@app.before_request
def ip_guard():
    if request.endpoint == "static" or request.path.startswith("/static/"):
        return
    if get_db().execute("SELECT 1 FROM ip_bans WHERE ip_hash=?", (ip_key(),)).fetchone():
        u = current_user()
        if not (u and u["is_admin"]):          # the admin can never be locked out
            return render_error(403, "Network suspended",
                                "Access from your network has been permanently suspended by the moderation "
                                "team. If you believe this is a mistake, contact the site administrator.")


@app.after_request
def headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ----------------------------------------------------------------------------
# Error pages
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


def render_error(code: int, title=None, message=None):
    d_title, d_msg = ERRORS.get(code, ("Something went wrong", "An unexpected error occurred."))
    title, message = title or d_title, message or d_msg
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
def legal_ctx():
    return {"admin_name": ADMIN_USERNAME, "contact_email": CONTACT_EMAIL, "updated": LEGAL_UPDATED,
            "grace_days": GRACE_DAYS, "cooldown": COOLDOWN, "max_mb": MAX_UPLOAD // (1024 * 1024)}


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/downloader")
def downloader():
    return render_template("downloader.html")


@app.route("/tetris")
@app.route("/tetris/play")
def tetris():
    return render_template("tetris.html", autostart=request.path.endswith("/play"))


@app.route("/login")
@app.route("/register")
def auth_page():
    if current_user():
        return redirect("/forum")
    return render_template("auth.html", mode="register" if request.path == "/register" else "login")


@app.route("/forum")
def forum():
    return render_template("forum.html")


@app.route("/settings")
def settings():
    if not current_user():
        return redirect("/login?next=/settings")
    return render_template("settings.html", **legal_ctx())


@app.route("/studio")
def studio_page():
    return render_template("studio.html")


@app.route("/bugs")
def bugs_page():
    u = current_user()
    if not u:
        return redirect("/login?next=/bugs")
    if not u["is_admin"]:
        abort(403)
    return render_template("bugs.html")


@app.route("/terms")
def terms():
    return render_template("terms.html", **legal_ctx())


@app.route("/privacy")
def privacy():
    return render_template("privacy.html", **legal_ctx())


# ----------------------------------------------------------------------------
# Account API
# ----------------------------------------------------------------------------
def public_user(u, db=None):
    if not u:
        return None
    out = {"username": u["username"], "is_admin": u["is_admin"], "is_mod": u["is_mod"],
           "suspension": u["suspension"], "delete_at": u["delete_at"], "grace_days": GRACE_DAYS}
    if db is not None:
        out["post_wait"] = cooldown_wait(db, u, "post")
        out["comment_wait"] = cooldown_wait(db, u, "comment")
    return out


@app.get("/api/me")
def api_me():
    u = current_user()
    out = public_user(u, get_db() if u else None)
    if out and u["is_admin"]:
        out["open_bugs"] = get_db().execute("SELECT COUNT(*) FROM bug_reports WHERE status='open'").fetchone()[0]
    return jsonify({"user": out})


@app.post("/api/register")
def api_register():
    if rate_limited("reg:" + client_ip(), 5, 600):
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
                "INSERT INTO users(username,username_lc,password_hash,created_at,last_ip) VALUES(?,?,?,?,?)",
                (username, username.lower(), generate_password_hash(password, method=PW_METHOD), now(), ip_key()))
    except sqlite3.IntegrityError:
        return jsonify({"error": "That username is already taken."}), 409
    row = db.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    return start_session(jsonify({"ok": True, "user": public_user(make_user(row))}), row["id"])


@app.post("/api/login")
def api_login():
    if rate_limited("login:" + client_ip(), 10, 300):
        return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
    data = request.get_json(silent=True) or {}
    username = clean(data.get("username"))
    password = str(data.get("password") or "")
    row = get_db().execute("SELECT * FROM users WHERE username_lc=?", (username.lower(),)).fetchone()
    ok = check_password_hash(row["password_hash"] if row else DUMMY_HASH, password)
    if not (row and ok):
        return jsonify({"error": "Wrong username or password."}), 401
    return start_session(jsonify({"ok": True, "user": public_user(make_user(row))}), row["id"])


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


@app.post("/api/account/password")
@require("user")
def api_change_password():
    u, db = current_user(), get_db()
    if rate_limited(f"pw:{u['id']}", 5, 600):
        return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
    data = request.get_json(silent=True) or {}
    current, new = str(data.get("current") or ""), str(data.get("new") or "")
    row = db.execute("SELECT password_hash FROM users WHERE id=?", (u["id"],)).fetchone()
    if not check_password_hash(row["password_hash"], current):
        return jsonify({"error": "Your current password is wrong."}), 403
    if not 8 <= len(new) <= 128:
        return jsonify({"error": "New password must be 8-128 characters."}), 400
    token = sha(request.cookies.get(COOKIE, ""))
    with db:
        db.execute("UPDATE users SET password_hash=? WHERE id=?",
                   (generate_password_hash(new, method=PW_METHOD), u["id"]))
        db.execute("DELETE FROM sessions WHERE user_id=? AND token_hash!=?", (u["id"], token))
    return jsonify({"ok": True})


@app.post("/api/account/logout-others")
@require("user")
def api_logout_others():
    u, db = current_user(), get_db()
    with db:
        db.execute("DELETE FROM sessions WHERE user_id=? AND token_hash!=?",
                   (u["id"], sha(request.cookies.get(COOKIE, ""))))
    return jsonify({"ok": True})


@app.post("/api/account/delete-request")
@require("user")
def api_delete_request():
    u, db = current_user(), get_db()
    if u["is_admin"]:
        return jsonify({"error": "The admin account can't be deleted from here."}), 400
    if rate_limited(f"pw:{u['id']}", 5, 600):
        return jsonify({"error": "Too many attempts. Try again in a few minutes."}), 429
    password = str((request.get_json(silent=True) or {}).get("password") or "")
    row = db.execute("SELECT password_hash FROM users WHERE id=?", (u["id"],)).fetchone()
    if not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "Wrong password."}), 403
    with db:
        db.execute("UPDATE users SET delete_requested_at=? WHERE id=?", (now(), u["id"]))
    return jsonify({"ok": True, "delete_at": now()})


@app.post("/api/account/delete-cancel")
@require("user")
def api_delete_cancel():
    u, db = current_user(), get_db()
    with db:
        db.execute("UPDATE users SET delete_requested_at=0 WHERE id=?", (u["id"],))
    return jsonify({"ok": True})


@app.get("/api/account/export")
@require("user")
def api_export():
    u, db = current_user(), get_db()
    posts = db.execute("SELECT id,title,body,link,image AS media,created_at FROM posts WHERE user_id=? ORDER BY id",
                       (u["id"],)).fetchall()
    comments = db.execute("SELECT id,post_id,body,created_at FROM comments WHERE user_id=? ORDER BY id",
                          (u["id"],)).fetchall()
    resp = jsonify({"username": u["username"], "exported_at": now(),
                    "posts": [dict(p) for p in posts], "comments": [dict(c) for c in comments]})
    resp.headers["Content-Disposition"] = "attachment; filename=my-data.json"
    return resp


def purge_deleted_accounts():
    """Permanently removes accounts whose deletion grace period has ended (posts, comments, votes, media)."""
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    cutoff = now() - GRACE_DAYS * 86400
    for r in con.execute("SELECT id FROM users WHERE delete_requested_at>0 AND delete_requested_at<=?",
                         (cutoff,)).fetchall():
        files = [x["image"] for x in con.execute(
            "SELECT image FROM posts WHERE user_id=? AND image IS NOT NULL", (r["id"],))]
        with con:
            for table in ("comment_reports", "reports", "votes", "comments", "posts", "sessions", "user_actions", "bug_reports"):
                con.execute(f"DELETE FROM {table} WHERE user_id=?", (r["id"],))   # explicit, in case a cascade is missing
            con.execute("DELETE FROM users WHERE id=?", (r["id"],))
        for f in files:
            try:
                os.remove(os.path.join(UPLOAD_DIR, f))
            except OSError:
                pass
    con.close()


def account_purger():
    while True:
        try:
            purge_deleted_accounts()
        except Exception as exc:       # never let the thread die
            app.logger.warning("purge failed: %s", exc)
        time.sleep(600)


threading.Thread(target=account_purger, daemon=True).start()


# ----------------------------------------------------------------------------
# Forum API
# ----------------------------------------------------------------------------
def sniff_media(b: bytes):
    """Returns (extension, kind) from the file's real contents, or None."""
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image"
    if b[:3] == b"\xff\xd8\xff":
        return "jpg", "image"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image"          # animated GIFs are kept as-is and animate in the feed
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp", "image"
    if b[4:8] == b"ftyp":
        return ("mov" if b[8:12] == b"qt  " else "mp4"), "video"
    if b[:4] == b"\x1a\x45\xdf\xa3":
        return "webm", "video"
    return None


def clean_link(s):
    s = clean(s)
    if not s:
        return ""
    if len(s) > 300 or re.search(r"[\s\x00-\x1f<>\"']", s):
        return None
    p = urlparse(s)
    return s if p.scheme in ("http", "https") and p.hostname else None


def like_escape(s):
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_clauses(q):
    where, args = [], []
    for w in q.split()[:5]:
        if w.startswith("#") and len(w) > 1:
            where.append("p.id IN (SELECT post_id FROM post_tags WHERE tag LIKE ? ESCAPE '\\')")
            args.append(like_escape(w[1:31].lower()) + "%")
        else:
            lk = "%" + like_escape(w[:50]) + "%"
            where.append("(p.title LIKE ? ESCAPE '\\' OR p.body LIKE ? ESCAPE '\\' OR u.username LIKE ? ESCAPE '\\')")
            args += [lk, lk, lk]
    return where, args


def query_posts(db, user, before=None, post_id=None, limit=10, q=""):
    uid = user["id"] if user else 0
    can_mod = bool(user and user["can_moderate"])
    where, wargs = [], []
    if post_id is not None:
        where.append("p.id=?")
        wargs.append(post_id)
    else:
        if before:
            where.append("p.id<?")
            wargs.append(before)
        sw, sa = search_clauses(q)
        where += sw
        wargs += sa
    rows = db.execute(f"""
        SELECT p.id, p.title, p.body, p.image, p.kind, p.link, p.edited_at, p.created_at, p.user_id,
          u.username, u.username_lc, u.role,
          (SELECT COALESCE(SUM(value=1),0)  FROM votes WHERE post_id=p.id) AS likes,
          (SELECT COALESCE(SUM(value=-1),0) FROM votes WHERE post_id=p.id) AS dislikes,
          (SELECT COUNT(*) FROM comments WHERE post_id=p.id) AS comments,
          (SELECT COUNT(*) FROM reports  WHERE post_id=p.id) AS reports,
          (SELECT value FROM votes WHERE post_id=p.id AND user_id=?) AS my_vote,
          (SELECT 1 FROM reports WHERE post_id=p.id AND user_id=?) AS my_report,
          (SELECT group_concat(ru.username || ': ' || COALESCE(NULLIF(r.reason,''),'(no reason)'), char(10))
             FROM reports r JOIN users ru ON ru.id=r.user_id WHERE r.post_id=p.id) AS notes
        FROM posts p JOIN users u ON u.id=p.user_id
        WHERE {' AND '.join(where) or '1=1'} ORDER BY p.id DESC LIMIT ?""",
                      [uid, uid] + wargs + [limit]).fetchall()
    return [{
        "id": r["id"], "title": r["title"], "body": r["body"], "link": r["link"], "kind": r["kind"],
        "image": f"/uploads/{r['image']}" if r["image"] else None,
        "created_at": r["created_at"], "edited_at": r["edited_at"], "author": r["username"],
        "author_role": role_of(r["username_lc"], r["role"]),
        "likes": r["likes"], "dislikes": r["dislikes"], "comments": r["comments"],
        "my_vote": r["my_vote"] or 0, "my_report": bool(r["my_report"]),
        "can_edit": bool(user and r["user_id"] == uid),
        "can_delete": bool(user and (can_mod or r["user_id"] == uid)),
        "reports": r["reports"] if can_mod else None,
        "report_notes": r["notes"] if can_mod else None,
    } for r in rows]


@app.get("/api/posts")
def api_posts():
    before = request.args.get("before", type=int)
    limit = min(max(request.args.get("limit", 10, type=int), 1), 25)
    q = clean(request.args.get("q"))[:100]
    return jsonify({"posts": query_posts(get_db(), current_user(), before=before, limit=limit, q=q)})


# Chunked, resumable uploads: a phone on a weak connection can fail a single 20MB request,
# so the browser sends small pieces and retries any that drop.
CHUNK_SIZE = 1024 * 1024
pending = {}                      # upload_id -> {user_id, size, received, path, ts, lock}
pending_lock = threading.Lock()


def drop_upload(upid):
    with pending_lock:
        info = pending.pop(upid, None)
    if info:
        try:
            os.remove(info["path"])
        except OSError:
            pass


def drop_stale_uploads():
    cutoff = time.time() - 3600
    for upid in [k for k, v in list(pending.items()) if v["ts"] < cutoff]:
        drop_upload(upid)


@app.post("/api/upload/init")
@require("active")
def api_upload_init():
    user, db = current_user(), get_db()
    data = request.get_json(silent=True) or {}
    for_studio = data.get("purpose") == "studio"
    if not for_studio:
        w = cooldown_wait(db, user, "post")
        if w:
            return cooldown_error(w, "posting")
    size = data.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        return jsonify({"error": "Invalid file size."}), 400
    if for_studio:
        if size > STUDIO_MAX_UPLOAD:
            return jsonify({"error": f"File is bigger than {STUDIO_MAX_MB} MB."}), 413
        if shutil.disk_usage(DATA_DIR).free < size * 3 + 300 * 1024 * 1024:
            return jsonify({"error": "The server is low on disk space right now. Try a smaller file later."}), 507
    elif size > MAX_UPLOAD:
        return jsonify({"error": "File is bigger than 20MB. Use a smaller file or post a link instead."}), 413
    mine = sorted((k for k, v in list(pending.items()) if v["user_id"] == user["id"]), key=lambda k: pending[k]["ts"])
    for old in mine[:-2]:             # at most 3 unfinished uploads per user
        drop_upload(old)
    upid = secrets.token_hex(16)
    path = os.path.join(UPLOAD_TMP, upid + ".part")
    open(path, "wb").close()
    with pending_lock:
        pending[upid] = {"user_id": user["id"], "size": size, "received": 0, "path": path,
                         "ts": time.time(), "lock": threading.Lock(),
                         "purpose": "studio" if for_studio else "post", "name": clean(data.get("name"))[:120]}
    app.logger.info("upload start: user=%s size=%.1fMB purpose=%s", user["username"], size / 1048576,
                    "studio" if for_studio else "post")
    return jsonify({"upload_id": upid, "chunk": STUDIO_CHUNK if for_studio else CHUNK_SIZE})


@app.put("/api/upload/<upid>")
@require("active")
def api_upload_chunk(upid):
    user = current_user()
    info = pending.get(upid) if re.fullmatch(r"[a-f0-9]{32}", upid) else None
    if not info or info["user_id"] != user["id"]:
        return jsonify({"error": "Upload expired. Please choose the file again."}), 404
    offset = request.args.get("offset", type=int)
    data = request.get_data(cache=False)
    if offset is None or offset < 0 or len(data) > 4 * 1024 * 1024:
        return jsonify({"error": "Bad chunk."}), 400
    with info["lock"]:
        got = info["received"]
        if offset > got:                                   # a piece went missing: tell the client where to resume
            return jsonify({"error": "Out of order.", "received": got}), 409
        data = data[got - offset:]                         # skip bytes we already have (a retried piece)
        if got + len(data) > info["size"]:
            return jsonify({"error": "Too much data for this upload."}), 400
        if data:
            with open(info["path"], "ab") as fh:
                fh.write(data)
            info["received"] = got + len(data)
        info["ts"] = time.time()
        return jsonify({"received": info["received"]})


def finish_upload(upid, user):
    """Validates a completed chunked upload and moves it into the public uploads folder."""
    info = pending.get(upid) if re.fullmatch(r"[a-f0-9]{32}", upid) else None
    if not info or info["user_id"] != user["id"] or info.get("purpose", "post") != "post":
        return None, None, (jsonify({"error": "Upload expired. Please choose the file again."}), 400)
    if info["received"] != info["size"]:
        return None, None, (jsonify({"error": f"Upload incomplete ({info['received']} of {info['size']} bytes). Please try again."}), 400)
    with open(info["path"], "rb") as fh:
        sniffed = sniff_media(fh.read(16))
    if not sniffed:
        drop_upload(upid)
        return None, None, (jsonify({"error": "Allowed files: PNG, JPG, GIF, WEBP images or MP4, MOV, WEBM videos."}), 400)
    ext, kind = sniffed
    name = f"{uuid.uuid4().hex}.{ext}"
    os.replace(info["path"], os.path.join(UPLOAD_DIR, name))
    with pending_lock:
        pending.pop(upid, None)
    app.logger.info("upload done: user=%s file=%s", user["username"], name)
    return name, kind, None


@app.post("/api/posts")
@require("active")
def api_create_post():
    user, db = current_user(), get_db()
    w = cooldown_wait(db, user, "post")
    if w:
        return cooldown_error(w, "posting")
    title, body = clean(request.form.get("title")), clean(request.form.get("body"))
    link = clean_link(request.form.get("link"))
    if not title or len(title) > 120:
        return jsonify({"error": "Title is required (max 120 characters)."}), 400
    if len(body) > 5000:
        return jsonify({"error": "Description is too long (max 5000 characters)."}), 400
    if link is None:
        return jsonify({"error": "That link isn't valid. Use a full http:// or https:// address."}), 400

    filename, kind = None, "image"
    upload_id = clean(request.form.get("upload_id"))
    if upload_id:
        filename, kind, problem = finish_upload(upload_id, user)
        if problem:
            return problem
    f = None if filename else (request.files.get("media") or request.files.get("image"))
    if f and f.filename:
        data = f.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            return jsonify({"error": "File is bigger than 20MB. Use a smaller file or post a link instead."}), 413
        sniffed = sniff_media(data)
        if not sniffed:
            return jsonify({"error": "Allowed files: PNG, JPG, GIF, WEBP images or MP4, MOV, WEBM videos."}), 400
        ext, kind = sniffed
        filename = f"{uuid.uuid4().hex}.{ext}"
        with open(os.path.join(UPLOAD_DIR, filename), "wb") as out:
            out.write(data)
    try:
        with db:
            cur = db.execute("INSERT INTO posts(user_id,title,body,image,kind,link,created_at) VALUES(?,?,?,?,?,?,?)",
                             (user["id"], title, body, filename, kind, link, now()))
            set_tags(db, cur.lastrowid, title, body)
            mark_action(db, user, "post")
    except Exception:
        if filename:
            try:
                os.remove(os.path.join(UPLOAD_DIR, filename))
            except OSError:
                pass
        raise
    return jsonify(query_posts(db, user, post_id=cur.lastrowid)[0]), 201


@app.put("/api/posts/<int:pid>")
@require("active")
def api_edit_post(pid):
    user, db = current_user(), get_db()
    row = db.execute("SELECT user_id FROM posts WHERE id=?", (pid,)).fetchone()
    if not row:
        return jsonify({"error": "Post not found."}), 404
    if row["user_id"] != user["id"]:
        return jsonify({"error": "Only the author can edit this post."}), 403
    data = request.get_json(silent=True) or {}
    title, body, link = clean(data.get("title")), clean(data.get("body")), clean_link(data.get("link"))
    if not title or len(title) > 120:
        return jsonify({"error": "Title is required (max 120 characters)."}), 400
    if len(body) > 5000:
        return jsonify({"error": "Description is too long (max 5000 characters)."}), 400
    if link is None:
        return jsonify({"error": "That link isn't valid. Use a full http:// or https:// address."}), 400
    with db:
        db.execute("UPDATE posts SET title=?, body=?, link=?, edited_at=? WHERE id=?", (title, body, link, now(), pid))
        set_tags(db, pid, title, body)
    return jsonify(query_posts(db, user, post_id=pid)[0])


def remove_upload(name):
    if name:
        try:
            os.remove(os.path.join(UPLOAD_DIR, name))
        except OSError:
            pass


@app.delete("/api/posts/<int:pid>")
@require("user")
def api_delete_post(pid):
    user, db = current_user(), get_db()
    row = db.execute("SELECT user_id, image FROM posts WHERE id=?", (pid,)).fetchone()
    if not row:
        return jsonify({"error": "Post not found."}), 404
    if not (user["can_moderate"] or row["user_id"] == user["id"]):
        return jsonify({"error": "You can't delete this post."}), 403
    with db:
        db.execute("DELETE FROM posts WHERE id=?", (pid,))   # votes/comments/reports/tags cascade
    remove_upload(row["image"])
    return jsonify({"ok": True})


@app.post("/api/posts/<int:pid>/vote")
@require("active")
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


COMMENT_SQL = ("SELECT c.id,c.body,c.created_at,c.user_id,u.username,u.username_lc,u.role FROM comments c "
               "JOIN users u ON u.id=c.user_id ")


def comment_json(r, user):
    return {"id": r["id"], "author": r["username"], "author_role": role_of(r["username_lc"], r["role"]),
            "body": r["body"], "created_at": r["created_at"],
            "can_delete": bool(user and (user["can_moderate"] or user["id"] == r["user_id"])),
            "mine": bool(user and user["id"] == r["user_id"])}


@app.get("/api/posts/<int:pid>/comments")
def api_comments(pid):
    user = current_user()
    rows = get_db().execute(COMMENT_SQL + "WHERE c.post_id=? ORDER BY c.id LIMIT 300", (pid,)).fetchall()
    return jsonify({"comments": [comment_json(r, user) for r in rows]})


@app.post("/api/posts/<int:pid>/comments")
@require("active")
def api_add_comment(pid):
    user, db = current_user(), get_db()
    w = cooldown_wait(db, user, "comment")
    if w:
        return cooldown_error(w, "commenting")
    body = clean((request.get_json(silent=True) or {}).get("body"))
    if not body or len(body) > 1000:
        return jsonify({"error": "Comment must be 1-1000 characters."}), 400
    if not db.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone():
        return jsonify({"error": "Post not found."}), 404
    with db:
        cur = db.execute("INSERT INTO comments(post_id,user_id,body,created_at) VALUES(?,?,?,?)",
                         (pid, user["id"], body, now()))
        mark_action(db, user, "comment")
    r = db.execute(COMMENT_SQL + "WHERE c.id=?", (cur.lastrowid,)).fetchone()
    return jsonify(comment_json(r, user)), 201


@app.delete("/api/comments/<int:cid>")
@require("user")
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


def do_report(table, col, owner_sql, target_id):
    user, db = current_user(), get_db()
    if rate_limited(f"rep:{user['id']}", 10, 600):
        return jsonify({"error": "Too many reports. Try again later."}), 429
    reason = clean((request.get_json(silent=True) or {}).get("reason"))[:200]
    row = db.execute(owner_sql, (target_id,)).fetchone()
    if not row:
        return jsonify({"error": "Not found."}), 404
    if row["user_id"] == user["id"]:
        return jsonify({"error": "You can't report your own content."}), 400
    with db:
        db.execute(f"INSERT OR IGNORE INTO {table}(user_id,{col},reason,created_at) VALUES(?,?,?,?)",
                   (user["id"], target_id, reason, now()))
    return jsonify({"ok": True})


@app.post("/api/posts/<int:pid>/report")
@require("active")
def api_report(pid):
    return do_report("reports", "post_id", "SELECT user_id FROM posts WHERE id=?", pid)


@app.post("/api/comments/<int:cid>/report")
@require("active")
def api_report_comment(cid):
    return do_report("comment_reports", "comment_id", "SELECT user_id FROM comments WHERE id=?", cid)


@app.route("/uploads/<name>")
def uploaded_media(name):
    if not re.fullmatch(r"[a-f0-9]{32}\.(png|jpg|gif|webp|mp4|mov|webm)", name):
        abort(404)
    return send_from_directory(UPLOAD_DIR, name, max_age=30 * 24 * 3600, conditional=True)   # Range = video seeking


# ----------------------------------------------------------------------------
# Moderation (mods + admin)
# ----------------------------------------------------------------------------
def target_problem(actor, row, ip=False):
    if not row:
        return "No such user."
    trole = role_of(row["username_lc"], row["role"])
    if trole == "admin":
        return "The admin can't be suspended."
    if row["id"] == actor["id"]:
        return "You can't do that to yourself."
    if trole == "mod" and not actor["is_admin"]:
        return "Only the admin can act on moderators."
    if ip and trole != "user":
        return "IP bans can't target staff accounts."
    return None


def find_user(name):
    return get_db().execute("SELECT * FROM users WHERE username_lc=?", (clean(name).lower(),)).fetchone()


@app.post("/api/mod/suspend")
@require("staff")
def api_suspend():
    actor, db = current_user(), get_db()
    data = request.get_json(silent=True) or {}
    row = find_user(data.get("username"))
    problem = target_problem(actor, row)
    if problem:
        return jsonify({"error": problem}), 400
    hours = data.get("hours")
    if hours == -1:
        until = -1
    elif isinstance(hours, (int, float)) and not isinstance(hours, bool) and 1 <= hours <= 24 * 365:
        until = now() + int(hours * 3600)
    else:
        return jsonify({"error": "Choose a valid duration."}), 400
    reason = clean(data.get("reason"))[:200]
    with db:
        db.execute("UPDATE users SET suspended_until=?, suspend_reason=?, suspended_by=? WHERE id=?",
                   (until, reason, actor["username"], row["id"]))
    return jsonify({"ok": True, "username": row["username"], "until": until})


@app.post("/api/mod/unsuspend")
@require("staff")
def api_unsuspend():
    actor, db = current_user(), get_db()
    row = find_user((request.get_json(silent=True) or {}).get("username"))
    problem = target_problem(actor, row)
    if problem:
        return jsonify({"error": problem}), 400
    with db:
        db.execute("UPDATE users SET suspended_until=0, suspend_reason='', suspended_by='' WHERE id=?", (row["id"],))
    return jsonify({"ok": True, "username": row["username"]})


@app.post("/api/mod/ipban")
@require("staff")
def api_ipban():
    actor, db = current_user(), get_db()
    data = request.get_json(silent=True) or {}
    row = find_user(data.get("username"))
    problem = target_problem(actor, row, ip=True)
    if problem:
        return jsonify({"error": problem}), 400
    h = row["last_ip"]
    if not h:
        return jsonify({"error": "No network recorded for this user yet (they haven't been active since the update)."}), 400
    admin_row = find_user(ADMIN_USERNAME)
    if h == ip_key() or (admin_row and h == admin_row["last_ip"]):
        return jsonify({"error": "That network is shared with you or the admin. Banning it would lock you out."}), 400
    reason = clean(data.get("reason"))[:200]
    with db:
        db.execute("INSERT OR IGNORE INTO ip_bans(ip_hash,username,reason,by_user,created_at) VALUES(?,?,?,?,?)",
                   (h, row["username"], reason, actor["username"], now()))
        db.execute("UPDATE users SET suspended_until=-1, suspend_reason=?, suspended_by=? WHERE id=?",
                   (reason or "IP ban", actor["username"], row["id"]))
    return jsonify({"ok": True, "username": row["username"]})


@app.post("/api/mod/ipunban")
@require("staff")
def api_ipunban():
    db = get_db()
    bid = (request.get_json(silent=True) or {}).get("id")
    with db:
        db.execute("DELETE FROM ip_bans WHERE id=?", (bid,))
    return jsonify({"ok": True})


@app.get("/api/mod/overview")
@require("staff")
def api_mod_overview():
    db = get_db()
    sus = db.execute("SELECT username,suspended_until,suspend_reason,suspended_by FROM users "
                     "WHERE suspended_until=-1 OR suspended_until>? ORDER BY username_lc", (now(),)).fetchall()
    bans = db.execute("SELECT id,username,reason,by_user,created_at FROM ip_bans ORDER BY id DESC LIMIT 100").fetchall()
    rp = db.execute("""
        SELECT p.id, p.title, u.username AS author, COUNT(*) AS count,
               group_concat(ru.username || ': ' || COALESCE(NULLIF(r.reason,''),'(no reason)'), char(10)) AS notes
        FROM reports r JOIN posts p ON p.id=r.post_id JOIN users u ON u.id=p.user_id JOIN users ru ON ru.id=r.user_id
        GROUP BY p.id ORDER BY count DESC, MAX(r.created_at) DESC LIMIT 50""").fetchall()
    rc = db.execute("""
        SELECT c.id, c.post_id, c.body, u.username AS author, COUNT(*) AS count,
               group_concat(ru.username || ': ' || COALESCE(NULLIF(r.reason,''),'(no reason)'), char(10)) AS notes
        FROM comment_reports r JOIN comments c ON c.id=r.comment_id JOIN users u ON u.id=c.user_id
             JOIN users ru ON ru.id=r.user_id
        GROUP BY c.id ORDER BY count DESC, MAX(r.created_at) DESC LIMIT 50""").fetchall()
    return jsonify({
        "suspended": [{"username": r["username"], "until": r["suspended_until"], "reason": r["suspend_reason"],
                       "by": r["suspended_by"]} for r in sus],
        "ip_bans": [dict(r) for r in bans],
        "reports": {"posts": [dict(r) for r in rp], "comments": [dict(r) for r in rc]}})


@app.post("/api/mod/dismiss")
@require("staff")
def api_dismiss():
    db = get_db()
    data = request.get_json(silent=True) or {}
    kind, tid = data.get("kind"), data.get("id")
    if kind not in ("post", "comment") or not isinstance(tid, int):
        return jsonify({"error": "Invalid request."}), 400
    with db:
        if kind == "post":
            db.execute("DELETE FROM reports WHERE post_id=?", (tid,))
        else:
            db.execute("DELETE FROM comment_reports WHERE comment_id=?", (tid,))
    return jsonify({"ok": True})


# ----------------------------------------------------------------------------
# FFmpeg studio (drag & drop media conversion; needs an account, runs one job at a time)
# ----------------------------------------------------------------------------
studio.init(STUDIO_DIR, os.path.join(DATA_DIR, "studio_caps.json"), workers=int(os.environ.get("STUDIO_WORKERS", "1")),
            max_out_mb=int(os.environ.get("STUDIO_MAX_OUT_MB", "500")), timeout_min=int(os.environ.get("STUDIO_TIMEOUT_MIN", "20")),
            keep_min=int(os.environ.get("STUDIO_KEEP_MIN", "10")), threads=int(os.environ.get("STUDIO_THREADS", "2")),
            selftest=os.environ.get("STUDIO_SELFTEST", "1") == "1")


@app.get("/api/studio/actions")
def api_studio_actions():
    d = studio.actions_json()
    d["limits"] = {"max_files": STUDIO_MAX_FILES, "max_mb": STUDIO_MAX_MB, "keep_min": studio.CFG["keep_min"]}
    return jsonify(d)


@app.post("/api/studio/preview")
def api_studio_preview():
    data = request.get_json(silent=True) or {}
    vals, err = studio.validate(data.get("action"), data.get("params"))
    if err:
        return jsonify({"error": err}), 400
    return jsonify({"command": studio.preview(data["action"], vals)})


@app.post("/api/studio/jobs")
@require("active")
def api_studio_submit():
    user = current_user()
    data = request.get_json(silent=True) or {}
    name = data.get("action")
    vals, err = studio.validate(name, data.get("params"))
    if err:
        return jsonify({"error": err}), 400
    reason = studio.CAPS["results"].get(name)
    if reason:
        return jsonify({"error": f"That action isn't available on this server: {reason}"}), 400
    if not shutil.which("ffmpeg") and not studio.is_image_action(name):
        return jsonify({"error": "FFmpeg isn't installed on the server. In Termux: pkg install ffmpeg"}), 503
    ups = data.get("uploads")
    if not isinstance(ups, list) or not 1 <= len(ups) <= STUDIO_MAX_FILES:
        return jsonify({"error": f"Add between 1 and {STUDIO_MAX_FILES} files."}), 400
    sub_text = ""
    if studio.needs_subtitle(name):
        sub_text = str(data.get("subtitle") or "")
        if not sub_text.strip() or len(sub_text) > 1_000_000:
            return jsonify({"error": "Add a subtitle file (.srt, .ass or .vtt, up to 1 MB)."}), 400
    if rate_limited(f"studio:{user['id']}", 12, 600):
        return jsonify({"error": "You've started a lot of jobs. Please wait a few minutes."}), 429
    if studio.active_count(user["id"]) + len(ups) > STUDIO_MAX_FILES:
        return jsonify({"error": "You already have jobs running. Wait for them to finish or stop them first."}), 429
    if studio.queue_size() + len(ups) > STUDIO_MAX_QUEUE:
        return jsonify({"error": "The studio is busy right now. Please try again in a minute."}), 429
    files = []
    for u in ups:
        upid = clean((u or {}).get("upload_id")) if isinstance(u, dict) else ""
        info = pending.get(upid) if re.fullmatch(r"[a-f0-9]{32}", upid) else None
        if (not info or info["user_id"] != user["id"] or info.get("purpose") != "studio"
                or info["received"] != info["size"]):
            return jsonify({"error": "An upload expired or didn't finish. Please add the file again."}), 400
        files.append({"upid": upid, "path": info["path"], "name": clean((u or {}).get("name")) or info.get("name") or "file"})
    for f in files:
        with pending_lock:
            pending.pop(f["upid"], None)
    jobs = studio.submit(user["id"], user["username"], name, vals, files, sub_text,
                         studio.clean_suffix(data.get("suffix", "_out")))
    app.logger.info("studio: %s queued %s (%d file(s))", user["username"], name, len(jobs))
    return jsonify({"jobs": [j.public() for j in jobs]}), 201


@app.get("/api/studio/jobs")
@require("user")
def api_studio_jobs():
    return jsonify({"jobs": studio.list_jobs(current_user()["id"])})


def _own_job(jid):
    user, job = current_user(), studio.get_job(jid)
    if not job or not (job.user_id == user["id"] or user["is_admin"]):
        return None
    return job


@app.delete("/api/studio/jobs/<jid>")
@require("user")
def api_studio_delete(jid):
    job = _own_job(jid)
    if not job:
        return jsonify({"error": "Job not found."}), 404
    studio.remove_job(job)
    return jsonify({"ok": True})


@app.get("/api/studio/jobs/<jid>/file")
@require("user")
def api_studio_file(jid):
    job = _own_job(jid)
    if not job or job.state != "done" or not job.out_path or not os.path.exists(job.out_path):
        return jsonify({"error": "That file has expired and was deleted. Run the job again."}), 404
    return send_file(job.out_path, as_attachment=True, download_name=job.dl_name)


# ----------------------------------------------------------------------------
# Bug reports (anyone can send one from the main menu; only the admin can read them)
# ----------------------------------------------------------------------------
BUG_AREAS = ("Main menu", "Media downloader", "FFmpeg Studio", "Tetris", "Forum", "Sign in / account", "Other")


@app.post("/api/bugs")
def api_bug_submit():
    u, db = current_user(), get_db()
    data = request.get_json(silent=True) or {}
    title, body = clean(data.get("title")), clean(data.get("body"))
    area = clean(data.get("area"))
    area = area if area in BUG_AREAS else "Other"
    if not 3 <= len(title) <= 100:
        return jsonify({"error": "Please give the bug a short title (3-100 characters)."}), 400
    if not 10 <= len(body) <= 2000:
        return jsonify({"error": "Please describe what happened (10-2000 characters)."}), 400
    # only real submissions count toward the limit, so a typo in the form never uses up someone's allowance
    if rate_limited("bug:" + client_ip(), 3, 600) or (u and rate_limited(f"bugu:{u['id']}", 3, 600)):
        return jsonify({"error": "You've sent a few reports already. Please try again in a few minutes."}), 429
    with db:
        db.execute("INSERT INTO bug_reports(user_id,title,body,area,ua,created_at) VALUES(?,?,?,?,?,?)",
                   (u["id"] if u else None, title, body, area, request.headers.get("User-Agent", "")[:250], now()))
    app.logger.info("bug report: %s (%s)", title[:60], u["username"] if u else "guest")
    return jsonify({"ok": True}), 201


@app.get("/api/bugs")
@require("admin")
def api_bug_list():
    db = get_db()
    status = request.args.get("status", "open")
    where, args = ("WHERE b.status=?", [status]) if status in ("open", "resolved") else ("", [])
    rows = db.execute(f"SELECT b.*, u.username FROM bug_reports b LEFT JOIN users u ON u.id=b.user_id "
                      f"{where} ORDER BY b.id DESC LIMIT 200", args).fetchall()
    counts = {r["status"]: r["n"] for r in db.execute("SELECT status, COUNT(*) AS n FROM bug_reports GROUP BY status")}
    return jsonify({"open": counts.get("open", 0), "resolved": counts.get("resolved", 0),
                    "bugs": [{"id": r["id"], "title": r["title"], "body": r["body"], "area": r["area"],
                              "username": r["username"], "ua": r["ua"], "status": r["status"],
                              "created_at": r["created_at"]} for r in rows]})


@app.post("/api/bugs/<int:bid>/status")
@require("admin")
def api_bug_status(bid):
    status = (request.get_json(silent=True) or {}).get("status")
    if status not in ("open", "resolved"):
        return jsonify({"error": "Invalid status."}), 400
    db = get_db()
    with db:
        cur = db.execute("UPDATE bug_reports SET status=? WHERE id=?", (status, bid))
    return (jsonify({"ok": True}) if cur.rowcount else (jsonify({"error": "Not found."}), 404))


@app.delete("/api/bugs/<int:bid>")
@require("admin")
def api_bug_delete(bid):
    db = get_db()
    with db:
        db.execute("DELETE FROM bug_reports WHERE id=?", (bid,))
    return jsonify({"ok": True})


# ----------------------------------------------------------------------------
# Admin: moderators
# ----------------------------------------------------------------------------
@app.get("/api/mods")
@require("admin")
def api_mods():
    rows = get_db().execute("SELECT username FROM users WHERE role='mod' ORDER BY username_lc").fetchall()
    return jsonify({"mods": [r["username"] for r in rows if r["username"].lower() != ADMIN_LC]})


@app.post("/api/users/role")
@require("admin")
def api_set_role():
    data = request.get_json(silent=True) or {}
    username, role = clean(data.get("username")), data.get("role")
    if role not in ("mod", "user"):
        return jsonify({"error": "Invalid role."}), 400
    if username.lower() == ADMIN_LC:
        return jsonify({"error": "The admin's role can't be changed."}), 400
    db = get_db()
    row = find_user(username)
    if not row:
        return jsonify({"error": f"No user named {username[:20]!r}."}), 404
    with db:
        db.execute("UPDATE users SET role=? WHERE id=?", (role, row["id"]))
    return jsonify({"ok": True, "username": row["username"], "role": role})


# ----------------------------------------------------------------------------
# Media downloader
# ----------------------------------------------------------------------------
file_registry = {}
registry_lock = threading.Lock()
update_lock = threading.Lock()
download_slots = threading.BoundedSemaphore(2)   # a phone can't handle many parallel yt-dlp jobs

ALLOWED_DOMAINS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com",
    "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "open.spotify.com", "spotify.com"
}
VIDEO_HEIGHT = {"HD": 1080, "MD": 720, "SD": 480}
AUDIO_BITRATES = {"320K", "256K", "192K", "128K"}

for _f in glob.glob(os.path.join(DOWNLOAD_DIR, "*")):     # leftovers from a previous run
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
            return str(json.loads(resp.read().decode("utf-8")).get("info", {}).get("version", "")).strip() or None
    except (URLError, HTTPError, TimeoutError, ValueError, OSError):
        return None


def check_and_update_ytdlp(use_pre=False):
    with update_lock:
        installed, latest = get_installed_ytdlp_version(), get_latest_pypi_ytdlp_version()
        if not use_pre and latest and installed == latest:
            return {"status": "up_to_date", "version": installed}
        pip_cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-U"]
        if use_pre:
            pip_cmd.append("--pre")
        pip_cmd.append("yt-dlp")
        try:
            proc = subprocess.run(pip_cmd, capture_output=True, text=True, timeout=240, check=True)
            return {"status": "updated", "previous_version": installed, "version": get_installed_ytdlp_version(),
                    "output_tail": (proc.stdout or "").splitlines()[-1] if proc.stdout else ""}
        except Exception as exc:
            return {"status": "update_failed", "installed": installed, "latest": latest, "error": str(exc)[:200]}


def is_safe_url(url: str) -> bool:
    if not url or len(url) > 500 or re.search(r'[\s\x00-\x1f\\\'"]', url):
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
            return str(json.loads(resp.read().decode("utf-8")).get("title", "")).strip()[:150] or None
    except Exception:
        return None


def safe_filename(title: str) -> str:
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", title or "")
    t = re.sub(r"\s+", " ", t).strip(" .")
    return t[:100] or "media"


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
        t, expired = time.time(), []
        with registry_lock:
            for fid, info in list(file_registry.items()):
                if t - info["timestamp"] >= 60:
                    expired.append(fid)
                    del file_registry[fid]
        for fid in expired:
            purge(fid)
        drop_stale_uploads()


threading.Thread(target=cleanup_worker, daemon=True).start()


@app.route("/api/ytdlp-status")
@require("admin")        # updating runs pip on your phone: admin only
def api_ytdlp_status():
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
    fps = 60 if str(data.get("fps", "30")) == "60" else 30

    if not is_safe_url(url):
        return jsonify({"error": "Invalid or unsupported URL. Please enter a valid YouTube, TikTok, or Spotify link."}), 400
    if fmt not in ("mp3", "mp4", "wav"):
        return jsonify({"error": "Invalid format selected."}), 400

    target_url, title_override = url, None
    if (urlparse(url).hostname or "").lower().endswith("spotify.com"):
        title_override = spotify_title(url)
        if not title_override:
            return jsonify({"error": "Could not read the Spotify track name. Check the link."}), 400
        target_url = f"ytsearch1:{title_override} audio"
        if fmt == "mp4":
            fmt = "mp3"

    if not download_slots.acquire(blocking=False):
        return jsonify({"error": "Server is busy with other downloads. Try again in a minute."}), 429

    file_id = uuid.uuid4().hex
    title_file = os.path.join(DOWNLOAD_DIR, f"{file_id}.title")
    cmd = [sys.executable, "-m", "yt_dlp", "-4", "--no-playlist", "--no-exec", "--restrict-filenames",
           "--retries", "3", "--print-to-file", "%(title)s", title_file,
           "-o", os.path.join(DOWNLOAD_DIR, f"{file_id}.%(ext)s")]
    if fmt in ("mp3", "wav"):
        cmd += ["-x", "--audio-format", fmt, "-f", "bestaudio/best"]
        if fmt == "mp3" and quality in AUDIO_BITRATES:
            cmd += ["--audio-quality", quality]
    else:
        h = VIDEO_HEIGHT.get(quality, 1080)
        if fps == 30:     # prefer <=30fps streams (much smaller files); fall back to anything if none exist
            sel = (f"bv*[height<={h}][fps<=30]+ba/b[height<={h}][fps<=30]/"
                   f"bv*[height<={h}]+ba/b[height<={h}]/b")
        else:
            sel = f"bv*[height<={h}]+ba/b[height<={h}]/b"
        cmd += ["-f", sel, "--merge-output-format", "mp4"]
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

    title = title_override
    if not title and os.path.exists(title_file):
        try:
            with open(title_file, encoding="utf-8") as tf:
                title = tf.readline().strip()
        except OSError:
            title = None
    try:
        os.remove(title_file)
    except OSError:
        pass

    found = [p for p in glob.glob(os.path.join(DOWNLOAD_DIR, file_id + ".*")) if not p.endswith(".title")]
    if not found:
        purge(file_id)
        return jsonify({"error": "File processing failed."}), 500
    ext = os.path.splitext(found[0])[1].lstrip(".") or fmt
    with registry_lock:
        file_registry[file_id] = {"path": found[0], "timestamp": time.time(),
                                  "filename": f"{safe_filename(title)}.{ext}"}
    return jsonify({"file_id": file_id, "download_url": f"/api/file/{file_id}", "expires_in": 60,
                    "filename": file_registry[file_id]["filename"]})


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
