"""Web layer for the FFmpeg studio.

The FFmpeg command builders come straight from the Tkinter helper (see ffmpeg_tools.py). This module adds
what a website needs around them:

  * strict validation of every setting (values end up inside FFmpeg filter strings, so free text is never
    passed through),
  * safe command assembly (no network protocols, size/thread limits, low CPU priority),
  * a small job queue that runs one conversion at a time (it's a phone!) with progress and cancel,
  * a self-test that runs every action once on a tiny clip and records which ones this server's FFmpeg
    cannot do (e.g. NVIDIA encoders on a phone).
"""
import collections
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
import queue

import ffmpeg_tools as FT

CFG = {"root": None, "caps_file": None, "max_out_mb": 500, "timeout_min": 20, "keep_min": 10, "threads": 2}

# ---------------------------------------------------------------------------
# Actions as the web page sees them
# ---------------------------------------------------------------------------
CATEGORY_ORDER = ["Convert & compress", "Edit video", "Audio", "Glitch effects", "Low quality", "Images & GIF", "Image spin"]


def category_of(name: str) -> str:
    if name.startswith(("Compress", "Convert", "Remux", "Web Optimize")):
        return "Convert & compress"
    if name.startswith("Glitch"):
        return "Glitch effects"
    if name.startswith("Low Quality"):
        return "Low quality"
    if name.startswith("Image -"):
        return "Image spin"
    if name in ("Extract Audio", "Remove Audio (Mute)", "Adjust Volume (dB)", "Normalize Audio (loudnorm)"):
        return "Audio"
    if name in ("Video to GIF", "Extract Frames (Images)", "Extract Thumbnail"):
        return "Images & GIF"
    return "Edit video"


NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")
BR_RE = re.compile(r"^\d{1,4}[kK]$")
TIME_RE = re.compile(r"^\d{1,2}(:\d{1,2}){0,2}(\.\d{1,3})?$|^\d+(\.\d+)?$")
COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def classify(label, choices, key) -> str:
    if key in ("edge", "bg"):
        return "color"
    if choices is None:
        return "text"
    vals = [c for c in choices if c != ""]
    if vals and all(TIME_RE.match(c) for c in vals) and any(":" in c for c in vals):
        return "time"
    if vals and all(NUM_RE.match(c) or BR_RE.match(c) for c in vals):
        return "bitrate" if any(BR_RE.match(c) for c in vals) else "number"
    return "choice"


def _bounds(label, choices):
    nums = [float(c.rstrip("kK")) for c in choices if c != ""]
    lo, hi = min(nums), max(nums)
    span = hi - lo
    low = lo - span
    if lo >= 0:
        low = max(0.0, low)
    high = hi if "px" in label.lower() else hi + span
    return low, high


def param_list(name):
    spec = FT.ACTIONS[name]
    items = FT._spec_params(spec)
    keys = spec.get("keys") or ["p1", "p2"]
    out = []
    for idx, ps in enumerate(items):
        if ps is None:
            continue
        label, default, choices = ps
        key = keys[idx] if idx < len(keys) else f"p{idx + 1}"
        typ = "file" if (name == "Burn-in Subtitles" and idx == 0) else classify(label, choices, key)
        p = {"idx": idx, "key": key, "label": label, "default": default,
             "choices": list(choices) if choices else None, "type": typ}
        if typ in ("number", "bitrate"):
            p["min"], p["max"] = _bounds(label, choices)
        out.append(p)
    return out


def slot_count(name) -> int:
    return max(2, len(FT._spec_params(FT.ACTIONS[name])))


def validate(name, values):
    """Returns (clean values list, error message or None). Nothing unvalidated ever reaches FFmpeg."""
    if name not in FT.ACTIONS:
        return None, "Unknown action."
    n = slot_count(name)
    raw = [str(v if v is not None else "").strip() for v in (values or [])][:n]
    raw += [""] * (n - len(raw))
    clean = [""] * n
    for p in param_list(name):
        v, t = raw[p["idx"]], p["type"]
        label = p["label"].rstrip(":")
        if t == "file":
            continue                                   # filled in by the server (uploaded subtitle file)
        if len(v) > 40:
            return None, f"'{label}' is too long."
        if v == "":
            clean[p["idx"]] = p["default"]
            continue
        if t == "choice":
            if v not in p["choices"]:
                return None, f"'{label}': pick one of the listed options."
        elif t == "time":
            if not TIME_RE.match(v):
                return None, f"'{label}': use a time like 00:01:30 or 90."
        elif t in ("number", "bitrate"):
            if t == "bitrate" and NUM_RE.match(v):
                v += "k"
            if not (BR_RE.match(v) if t == "bitrate" else NUM_RE.match(v)):
                return None, f"'{label}': enter a number" + (" like 128k." if t == "bitrate" else ".")
            num = float(v.rstrip("kK"))
            if not p["min"] <= num <= p["max"]:
                return None, f"'{label}': keep it between {p['min']:g} and {p['max']:g}."
        elif t == "color":
            match = next((c for c in p["choices"] if c.lower() == v.lower()), None)
            if match is not None:
                v = match
            elif not COLOR_RE.match(v):
                return None, f"'{label}': pick a color name or a hex code like #ff8800."
        else:
            return None, f"'{label}' can't be set."
        clean[p["idx"]] = v
    return clean, None


def needs_subtitle(name) -> bool:
    return name == "Burn-in Subtitles"


def is_image_action(name) -> bool:
    return bool(FT.ACTIONS[name].get("python"))


def out_ext(name, vals) -> str:
    ext = FT.ACTIONS[name]["ext"]
    return ext(vals[0], vals[1]) if callable(ext) else ext


# ---------------------------------------------------------------------------
# Names and commands
# ---------------------------------------------------------------------------
def base_name(filename) -> str:
    stem = os.path.splitext(os.path.basename(filename or "file"))[0]
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    return stem[:60] or "file"


def clean_suffix(s) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", str(s or ""))[:30]


def safe_in_ext(filename) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    return ext if re.fullmatch(r"\.[a-z0-9]{1,5}", ext) else ""


def ffmpeg_cmd(name, inp, out, vals) -> list:
    args = FT.ACTIONS[name]["build"](inp, out, vals[0], vals[1])
    extra = ["-threads", str(CFG["threads"]), "-fs", str(CFG["max_out_mb"] * 1024 * 1024)]
    if name == "Extract Frames (Images)":
        extra += ["-frames:v", "500"]
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
           "-progress", "pipe:1", "-nostats", "-y"] + args[:-1] + extra + args[-1:]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "10"] + cmd
    return cmd


def preview(name, vals) -> str:
    spec = FT.ACTIONS[name]
    ext = out_ext(name, vals)
    if spec.get("python"):
        opts = ", ".join(f"{k}={vals[i]}" for i, k in enumerate(spec["keys"]))
        return f"Pillow render: image.png -> output{ext}   ({opts})"
    return shlex.join(["ffmpeg", "-y"] + spec["build"]("input.mp4", f"output{ext}", vals[0], vals[1]))


# ---------------------------------------------------------------------------
# Input checks (stop disguised or dangerous files before FFmpeg opens them)
# ---------------------------------------------------------------------------
ALLOWED_FORMATS = {"mov", "mp4", "m4a", "3gp", "3g2", "mj2", "matroska", "webm", "avi", "flv", "mpeg", "mpegts", "ogg",
                   "wav", "mp3", "flac", "aac", "asf", "gif", "ac3", "eac3", "dts", "amr", "aiff", "caf", "wv", "w64",
                   "mxf", "nut", "h264", "hevc", "mpegvideo", "m4v", "rm", "ape", "tta", "ivf", "opus", "oga"}
BLOCKED_FORMATS = {"hls", "applehttp", "concat", "ffconcat", "sdp", "rtp", "rtsp", "dash", "mpd", "lavfi", "tty", "srt"}


def probe_media(path):
    """(ok, error message, duration in seconds)"""
    probe = shutil.which("ffprobe")
    if not probe:
        return False, "ffprobe isn't installed on the server (it ships with FFmpeg).", 0.0
    try:
        r = subprocess.run([probe, "-v", "error", "-protocol_whitelist", "file", "-show_entries",
                            "format=format_name,duration", "-of", "json", path],
                           capture_output=True, text=True, timeout=30)
        fmt = json.loads(r.stdout or "{}").get("format") or {}
    except Exception:
        return False, "That file couldn't be read as media.", 0.0
    names = set(str(fmt.get("format_name", "")).split(","))
    if r.returncode != 0 or not names - {""}:
        return False, "That file couldn't be read as media. Is it a video or audio file?", 0.0
    if names & BLOCKED_FORMATS or not names & ALLOWED_FORMATS:
        return False, "That file type isn't supported.", 0.0
    try:
        return True, "", float(fmt.get("duration") or 0)
    except ValueError:
        return True, "", 0.0


def check_image(path):
    try:
        from PIL import Image
    except ImportError:
        return False, "Pillow isn't installed on the server (pip install pillow)."
    try:
        with Image.open(path) as im:
            if im.format not in ("PNG", "JPEG", "WEBP", "BMP", "GIF", "TIFF"):
                return False, "Use a PNG, JPG, WEBP, BMP, GIF or TIFF image."
            if im.width * im.height > 40_000_000:
                return False, "That image is too large (over 40 megapixels)."
    except Exception:
        return False, "That file couldn't be read as an image."
    return True, ""


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
class Job:
    def __init__(self, user_id, username, action, vals, name, dirpath, suffix):
        self.id = uuid.uuid4().hex[:16]
        self.user_id, self.username, self.action, self.vals = user_id, username, action, vals
        self.name, self.dir, self.suffix = name, dirpath, suffix
        self.in_path = self.out_path = self.dl_name = None
        self.state, self.pct, self.error, self.tail = "queued", 0, "", []
        self.cancel = False
        self.proc = None
        self.created, self.finished, self.size = time.time(), 0.0, 0

    def public(self, position=0):
        keep = CFG["keep_min"] * 60
        return {"id": self.id, "name": self.name, "action": self.action, "state": self.state, "pct": self.pct,
                "error": self.error, "details": self.tail[-12:] if self.state == "error" else [],
                "dl_name": self.dl_name if self.state == "done" else None, "size": self.size,
                "position": position if self.state == "queued" else 0,
                "expires_in": max(0, int(self.finished + keep - time.time())) if self.finished else None}


_jobs = {}
_lock = threading.Lock()
_queue = queue.Queue()


def _kill(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        threading.Timer(3, lambda: proc.poll() is None and proc.kill()).start()


def friendly_error(text: str) -> str:
    t = text or ""
    m = re.search(r"Unknown encoder '([^']+)'", t)
    if m:
        return f"This server's FFmpeg doesn't have the '{m.group(1)}' encoder."
    m = re.search(r"No such filter: '([^']+)'", t)
    if m:
        return f"This server's FFmpeg doesn't have the '{m.group(1)}' filter."
    if "Invalid data found" in t or "moov atom not found" in t:
        return "That file looks damaged or isn't a media file."
    if "Cannot load" in t or "Cannot open" in t or "No such device" in t:
        return "FFmpeg couldn't use the hardware encoder on this server."
    if "does not contain any stream" in t or "Output file does not contain" in t:
        return "That file has no video/audio to work on for this action."
    if "Invalid argument" in t or "Error initializing" in t or "Error reinitializing filters" in t:
        return "FFmpeg rejected these settings for this file. Try different values."
    return "FFmpeg couldn't finish this job."


def _supervise(job, proc, on_line):
    """Reads a child process' stdout until it ends, with cancel + timeout handling. Returns the exit code."""
    job.proc = proc
    timed_out = []

    def too_slow():
        timed_out.append(1)
        _kill(proc)

    timer = threading.Timer(CFG["timeout_min"] * 60, too_slow)
    timer.start()
    try:
        for line in proc.stdout:
            if job.cancel:
                break
            on_line(line)
        if job.cancel:
            _kill(proc)
        rc = proc.wait()
    finally:
        timer.cancel()
        job.proc = None
    if timed_out:
        job.error = f"Stopped: it took longer than {CFG['timeout_min']} minutes."
        return -1
    return rc


def _run_ffmpeg(job, base):
    if not shutil.which("ffmpeg"):
        job.error = "FFmpeg isn't installed on the server. In Termux: pkg install ffmpeg"
        return False
    ok, err, dur = probe_media(job.in_path)
    if not ok:
        job.error = err
        return False
    ext = out_ext(job.action, job.vals)
    frames = job.action == "Extract Frames (Images)"
    if frames:
        os.makedirs(os.path.join(job.dir, "frames"), exist_ok=True)
        out = os.path.join(job.dir, "frames", "out" + ext)
    else:
        out = os.path.join(job.dir, "out" + ext)
    cmd = ffmpeg_cmd(job.action, job.in_path, out, job.vals)
    tail = collections.deque(maxlen=40)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace")
    drain = threading.Thread(target=lambda: [tail.append(l.rstrip()) for l in proc.stderr], daemon=True)
    drain.start()

    def on_line(line):
        k, _, v = line.strip().partition("=")
        if k in ("out_time_us", "out_time_ms") and v.isdigit() and dur > 0:
            job.pct = max(job.pct, min(99, int(int(v) / 1e6 / dur * 100)))

    rc = _supervise(job, proc, on_line)
    drain.join(2)
    job.tail = list(tail)
    if job.cancel:
        return False
    if rc != 0:
        job.error = job.error or friendly_error("\n".join(tail))
        return False
    if frames:
        files = sorted(os.listdir(os.path.join(job.dir, "frames")))
        if not files:
            job.error = "No frames were produced."
            return False
        job.out_path = os.path.join(job.dir, "out.zip")
        with zipfile.ZipFile(job.out_path, "w", zipfile.ZIP_STORED) as z:
            for f in files:
                z.write(os.path.join(job.dir, "frames", f), f"{base}_{f.split('_')[-1]}")
        shutil.rmtree(os.path.join(job.dir, "frames"), ignore_errors=True)
        job.dl_name = f"{base}{job.suffix}.zip"
    else:
        if not os.path.exists(out) or os.path.getsize(out) == 0:
            job.error = ("FFmpeg didn't produce any output. If you set a start or thumbnail time, "
                         "make sure it is inside the video.")
            return False
        job.out_path = out
        job.dl_name = f"{base}{job.suffix}{ext}"
    return True


def _run_python(job, base):
    ok, err = check_image(job.in_path)
    if not ok:
        job.error = err
        return False
    spec = FT.ACTIONS[job.action]
    ext = out_ext(job.action, job.vals)
    out = os.path.join(job.dir, "out" + ext)
    opts = {k: job.vals[i] for i, k in enumerate(spec["keys"])}
    payload = json.dumps({"action": job.action, "inp": job.in_path, "out": out, "opts": opts})
    proc = subprocess.Popen([sys.executable, FT.__file__, payload], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace")
    tail = collections.deque(maxlen=40)

    def on_line(line):
        tail.append(line.rstrip())
        m = re.search(r"frame (\d+)/(\d+)", line)
        if m:
            job.pct = max(job.pct, min(99, int(int(m.group(1)) * 100 / max(1, int(m.group(2))))))

    rc = _supervise(job, proc, on_line)
    job.tail = list(tail)
    if job.cancel:
        return False
    if rc != 0 or not os.path.exists(out):
        job.error = job.error or "The image render failed."
        return False
    job.out_path, job.dl_name = out, f"{base}{job.suffix}{ext}"
    return True


def execute(job):
    """Runs one job to completion (used by the worker threads and by the self-test)."""
    job.state, job.pct = "running", 0
    base = base_name(job.name)
    try:
        ok = _run_python(job, base) if is_image_action(job.action) else _run_ffmpeg(job, base)
        if job.cancel:
            job.state = "cancelled"
        elif ok:
            job.size = os.path.getsize(job.out_path)
            if job.size >= CFG["max_out_mb"] * 1024 * 1024 * 0.99:
                job.state, job.error = "error", f"The result would be bigger than {CFG['max_out_mb']} MB."
            elif job.size == 0:
                job.state, job.error = "error", "FFmpeg produced an empty file."
            else:
                job.state, job.pct = "done", 100
        else:
            job.state = "error"
            job.error = job.error or "The job failed."
    except Exception as exc:                       # never let a worker thread die
        job.state, job.error = "error", f"Unexpected error: {str(exc)[:120]}"
    job.finished = time.time()
    if job.in_path:
        try:
            os.remove(job.in_path)                 # the upload is deleted as soon as the job ends
        except OSError:
            pass


def _worker():
    while True:
        job = _queue.get()
        if job.state == "queued" and not job.cancel:
            execute(job)


def active_count(user_id) -> int:
    with _lock:
        return sum(1 for j in _jobs.values() if j.user_id == user_id and j.state in ("queued", "running"))


def queue_size() -> int:
    with _lock:
        return sum(1 for j in _jobs.values() if j.state in ("queued", "running"))


def submit(user_id, username, action, vals, files, sub_text, suffix):
    """files: [{'path': tmp upload path, 'name': original filename}]. Returns the new jobs."""
    out = []
    for f in files:
        job = Job(user_id, username, action, list(vals), f["name"], None, suffix)
        job.dir = os.path.join(CFG["root"], job.id)
        os.makedirs(job.dir)
        job.in_path = os.path.join(job.dir, "in" + safe_in_ext(f["name"]))
        shutil.move(f["path"], job.in_path)
        if needs_subtitle(action):
            ext = ".ass" if "[Script Info]" in (sub_text or "")[:400] else ".srt"
            sub = os.path.join(job.dir, "subs" + ext)
            with open(sub, "w", encoding="utf-8") as fh:
                fh.write(sub_text or "")
            job.vals[0] = sub
        with _lock:
            _jobs[job.id] = job
        _queue.put(job)
        out.append(job)
    return out


def list_jobs(user_id):
    with _lock:
        mine = sorted((j for j in _jobs.values() if j.user_id == user_id), key=lambda j: -j.created)[:30]
        waiting = sorted((j for j in _jobs.values() if j.state == "queued"), key=lambda j: j.created)
        order = {j.id: i + 1 for i, j in enumerate(waiting)}
        return [j.public(order.get(j.id, 0)) for j in mine]


def get_job(job_id):
    with _lock:
        return _jobs.get(job_id)


def remove_job(job):
    """Cancels (if running) and deletes a job and its files."""
    job.cancel = True
    _kill(job.proc)
    with _lock:
        _jobs.pop(job.id, None)
    if job.dir and job.state != "running":
        shutil.rmtree(job.dir, ignore_errors=True)
    elif job.dir:                                  # still shutting down: clean up shortly
        threading.Timer(6, lambda: shutil.rmtree(job.dir, ignore_errors=True)).start()


def _cleanup_loop():
    while True:
        time.sleep(10)
        cutoff = time.time() - CFG["keep_min"] * 60
        with _lock:
            old = [j for j in _jobs.values() if j.finished and j.finished < cutoff]
            for j in old:
                _jobs.pop(j.id, None)
        for j in old:
            shutil.rmtree(j.dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Capability self-test: run each action once on a tiny 12-second clip
# ---------------------------------------------------------------------------
CAPS = {"state": "unknown", "results": {}, "version": ""}


def ffmpeg_version() -> str:
    try:
        r = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=15)
        return (r.stdout.splitlines() or [""])[0]
    except Exception:
        return ""


def _tiny_png(path):
    try:
        from PIL import Image
        im = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        for x in range(8, 56):
            for y in range(8, 56):
                im.putpixel((x, y), (200, 40 + x * 3, 90, 255))
        im.save(path)
        return True
    except Exception:
        return False


def _probe_all():
    ver = ffmpeg_version()
    CAPS["version"] = ver
    names = sorted(FT.ACTIONS)
    try:
        cached = json.load(open(CFG["caps_file"]))
        if cached.get("version") == ver and sorted(cached.get("results", {})) == names:
            CAPS.update(state="ready", results=cached["results"])
            return
    except Exception:
        pass
    if not ver or not shutil.which("ffprobe"):
        CAPS.update(state="ready", results={n: "FFmpeg/ffprobe isn't installed on the server." for n in names if not is_image_action(n)})
        return
    CAPS["state"] = "running"
    work = os.path.join(CFG["root"], "_selftest")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    clip, png, subs = (os.path.join(work, n) for n in ("clip.mp4", "pic.png", "s.srt"))
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=128x72:rate=8:duration=12",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=12", "-c:v", "mpeg4", "-c:a", "aac",
                        "-pix_fmt", "yuv420p", "-shortest", clip], capture_output=True, text=True)
    has_png = _tiny_png(png)
    with open(subs, "w") as fh:
        fh.write("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    results = {}
    for n in names:
        if r.returncode != 0 and not is_image_action(n):
            results[n] = "FFmpeg couldn't run its self-test."
            continue
        if is_image_action(n) and not has_png:
            results[n] = "Needs Pillow (pip install pillow)."
            continue
        vals, _ = validate(n, [])
        job_dir = os.path.join(work, uuid.uuid4().hex[:8])
        os.makedirs(job_dir)
        shutil.copy(png if is_image_action(n) else clip, os.path.join(job_dir, "in" + (".png" if is_image_action(n) else ".mp4")))
        job = Job(0, "selftest", n, vals, "test", job_dir, "")
        job.in_path = os.path.join(job_dir, "in" + (".png" if is_image_action(n) else ".mp4"))
        if needs_subtitle(n):
            job.vals[0] = subs
        if n in ("Image - 2D Spin to GIF (flat)", "Image - 2D Thick Spin to GIF"):
            job.vals[2] = "6"                       # a few frames is plenty for a test
        execute(job)
        results[n] = None if job.state == "done" else (job.error or "Failed its self-test.")[:140]
    shutil.rmtree(work, ignore_errors=True)
    CAPS.update(state="ready", results=results)
    try:
        json.dump({"version": ver, "results": results}, open(CFG["caps_file"], "w"))
    except OSError:
        pass


def _probe_safely():
    try:
        _probe_all()
    except Exception:
        CAPS["state"] = "ready"


# ---------------------------------------------------------------------------
# Public helpers for the web routes
# ---------------------------------------------------------------------------
def actions_json():
    out = []
    for name in FT.ACTIONS:
        spec = FT.ACTIONS[name]
        reason = CAPS["results"].get(name)
        out.append({"name": name, "category": category_of(name), "hint": spec.get("hint", ""),
                    "kind": "image" if is_image_action(name) else "media", "needs_sub": needs_subtitle(name),
                    "params": param_list(name), "slots": slot_count(name),
                    "available": reason is None, "reason": reason})
    out.sort(key=lambda a: CATEGORY_ORDER.index(a["category"]))
    return {"actions": out, "categories": CATEGORY_ORDER, "checking": CAPS["state"] in ("unknown", "running"),
            "ffmpeg": bool(shutil.which("ffmpeg"))}


def init(root, caps_file, workers=1, max_out_mb=500, timeout_min=20, keep_min=10, threads=2, selftest=True):
    CFG.update(root=root, caps_file=caps_file, max_out_mb=max_out_mb, timeout_min=timeout_min,
               keep_min=keep_min, threads=threads)
    os.makedirs(root, exist_ok=True)
    for child in os.listdir(root):                 # leftovers from a previous run
        shutil.rmtree(os.path.join(root, child), ignore_errors=True)
    for _ in range(max(1, workers)):
        threading.Thread(target=_worker, daemon=True).start()
    threading.Thread(target=_cleanup_loop, daemon=True).start()
    if selftest:
        threading.Thread(target=_probe_safely, daemon=True).start()
