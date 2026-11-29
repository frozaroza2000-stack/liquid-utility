import os
import re
import sys
import json
import time
import uuid
import shutil
import threading
import subprocess
from urllib.parse import urlparse
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError
from flask import Flask, render_template, request, jsonify, send_file, abort
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
# Essential for running smoothly behind Cloudflare Tunnel & Render reverse proxies
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

DOWNLOAD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "temp_downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# Track files and their last access/creation timestamp for 60s auto-deletion
file_registry = {}
registry_lock = threading.Lock()

# Track yt-dlp update checks so we don't run pip on every request
update_lock = threading.Lock()
last_update_check = 0.0
UPDATE_CHECK_INTERVAL_SECONDS = 6 * 3600  # Check at most once every 6 hours

# Strict domain whitelist to prevent SSRF, local file access, or command injection
ALLOWED_DOMAINS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "music.youtube.com",
    "tiktok.com", "www.tiktok.com", "vm.tiktok.com", "vt.tiktok.com",
    "open.spotify.com", "spotify.com"
}


def get_installed_ytdlp_version() -> str | None:
    try:
        res = subprocess.run(
            [sys.executable, "-m", "yt_dlp", "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=True,
        )
        return res.stdout.strip() or None
    except Exception:
        return None


def get_latest_pypi_ytdlp_version() -> str | None:
    req = Request(
        "https://pypi.org/pypi/yt-dlp/json",
        headers={"User-Agent": "liquid-utility-suite/1.0"},
    )
    try:
        with urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            return str(payload.get("info", {}).get("version", "")).strip() or None
    except (URLError, HTTPError, TimeoutError, ValueError, OSError):
        return None


def ensure_ytdlp_up_to_date(force: bool = False) -> dict:
    """Check if yt-dlp matches PyPI latest version; if not, run pip install -U yt-dlp[default]."""
    global last_update_check
    with update_lock:
        now = time.time()
        if not force and (now - last_update_check) < UPDATE_CHECK_INTERVAL_SECONDS:
            return {"status": "skipped_cooldown"}

        last_update_check = now
        installed = get_installed_ytdlp_version()
        latest = get_latest_pypi_ytdlp_version()

        if latest and installed == latest:
            return {"status": "up_to_date", "version": installed}

        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-U", "yt-dlp[default]"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=180,
                check=True,
            )
            new_ver = get_installed_ytdlp_version()
            return {
                "status": "updated",
                "previous_version": installed,
                "version": new_ver,
                "output_tail": (proc.stdout or "").splitlines()[-1] if proc.stdout else "",
            }
        except Exception as exc:
            return {"status": "update_failed", "installed": installed, "latest": latest, "error": str(exc)[:200]}


def is_safe_url(url: str) -> bool:
    if not url or len(url) > 500:
        return False
    # Reject control chars, spaces, quotes, or backslashes while allowing normal query strings (&, =, ?)
    if re.search(r'[\s\x00-\x1f\\\'"]', url):
        return False
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower()
        return hostname in ALLOWED_DOMAINS
    except Exception:
        return False


def resolve_cookies_file(job_id: str):
    """Copy read-only secret cookies into a per-job writable temp file so yt-dlp can update them safely."""
    render_secret_path = "/etc/secrets/cookies.txt"
    local_cookies_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")
    env_cookies = os.environ.get("COOKIES_TXT", "").strip()
    writable_path = os.path.join(DOWNLOAD_DIR, f"cookies_{job_id}.txt")

    try:
        if os.path.isfile(render_secret_path):
            shutil.copyfile(render_secret_path, writable_path)
            return writable_path
        if os.path.isfile(local_cookies_path):
            shutil.copyfile(local_cookies_path, writable_path)
            return writable_path
        if env_cookies:
            with open(writable_path, "w", encoding="utf-8") as f:
                f.write(env_cookies + "\n")
            return writable_path
    except OSError:
        pass
    return None


def cleanup_worker():
    """Background thread that deletes files untouched for 60 seconds."""
    while True:
        time.sleep(5)
        now = time.time()
        to_delete = []
        with registry_lock:
            for file_id, info in list(file_registry.items()):
                if now - info["timestamp"] >= 60:
                    to_delete.append((file_id, info["path"]))
                    del file_registry[file_id]
        for _, path in to_delete:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass


threading.Thread(target=cleanup_worker, daemon=True).start()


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


@app.route("/api/ytdlp-status")
def api_ytdlp_status():
    force = request.args.get("force", "").lower() in ("1", "true", "yes")
    info = ensure_ytdlp_up_to_date(force=force)
    info["current_version"] = get_installed_ytdlp_version()
    return jsonify(info)


@app.route("/api/download", methods=["POST"])
def api_download():
    ensure_ytdlp_up_to_date(force=False)

    data = request.get_json(silent=True) or {}
    url = str(data.get("url", "")).strip()
    platform = str(data.get("platform", "youtube")).lower()
    fmt = str(data.get("format", "mp4")).lower()

    if not is_safe_url(url):
        return jsonify({
            "error": "Invalid or unsupported URL. Please enter a valid YouTube, TikTok, or Spotify link."
        }), 400

    if fmt not in ("mp3", "mp4", "wav"):
        return jsonify({"error": "Invalid format selected."}), 400

    file_id = uuid.uuid4().hex
    out_template = os.path.join(DOWNLOAD_DIR, f"{file_id}.%(ext)s")

    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "--no-exec",
        "--restrict-filenames",
        "--retries", "3",
        "--js-runtimes", "deno",
        "--remote-components", "ejs:github",
        "-o", out_template,
    ]

    cookies_file = resolve_cookies_file(file_id)
    if cookies_file:
        cmd.extend(["--cookies", cookies_file])

    target_url = url
    if platform == "spotify" or "spotify.com" in url:
        slug = urlparse(url).path.split("/")[-1].split("?")[0].replace("-", " ").strip()
        if not slug:
            return jsonify({"error": "Could not read Spotify track name from URL."}), 400
        target_url = f"ytsearch1:{slug} audio"
        if fmt == "mp4":
            fmt = "mp3"

    if fmt in ("mp3", "wav"):
        cmd.extend(["-x", "--audio-format", fmt, "-f", "bestaudio/best"])
    else:
        cmd.extend(["-f", "bestvideo+bestaudio/best", "--merge-output-format", "mp4"])

    cmd.append(target_url)

    try:
        subprocess.run(
            cmd,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
    except FileNotFoundError:
        return jsonify({"error": "yt-dlp is not installed on the server."}), 500
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Download timed out. Try a shorter video."}), 504
    except subprocess.CalledProcessError as exc:
        err_lines = [line.strip() for line in (exc.stderr or "").splitlines() if line.strip()]
        important = next(
            (line for line in reversed(err_lines) if line.startswith("ERROR:")),
            err_lines[-1] if err_lines else "Failed to fetch media.",
        )
        return jsonify({"error": important[:240]}), 400
    finally:
        if cookies_file and os.path.exists(cookies_file):
            try:
                os.remove(cookies_file)
            except OSError:
                pass

    # Find generated file
    downloaded_file = None
    for fname in os.listdir(DOWNLOAD_DIR):
        if fname.startswith(file_id):
            downloaded_file = os.path.join(DOWNLOAD_DIR, fname)
            break

    if not downloaded_file or not os.path.exists(downloaded_file):
        return jsonify({"error": "File processing failed."}), 500

    with registry_lock:
        file_registry[file_id] = {
            "path": downloaded_file,
            "timestamp": time.time(),
            "filename": f"liquid_media.{fmt}",
        }

    return jsonify({
        "file_id": file_id,
        "download_url": f"/api/file/{file_id}",
        "expires_in": 60,
    })


@app.route("/api/file/<file_id>")
def serve_file(file_id):
    # Strictly validate hex UUID format
    if not re.fullmatch(r"[a-f0-9]{32}", file_id):
        abort(400)

    with registry_lock:
        info = file_registry.get(file_id)
        if not info or not os.path.exists(info["path"]):
            return jsonify({"error": "File expired and was automatically deleted to save space."}), 404
        # Reset the 1-minute auto-delete timer whenever user downloads or re-downloads!
        info["timestamp"] = time.time()
        file_path = info["path"]
        download_name = info["filename"]

    return send_file(file_path, as_attachment=True, download_name=download_name)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, threaded=True)