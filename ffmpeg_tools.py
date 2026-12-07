"""FFmpeg action table + command builders.

Taken unchanged from the Tkinter helper (ffmpeg.py): every builder, preset list and the ACTIONS table
below is that script's own code, so the website produces exactly the same FFmpeg commands as the desktop
app. Only the Tkinter window was removed, and a tiny command-line entry point was added at the bottom so
the image-spin actions (Pillow) can run in a separate process.
"""
import math
import os
import shlex
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
X264_PRESETS = ["ultrafast", "superfast", "veryfast", "faster", "fast",
                "medium", "slow", "slower", "veryslow"]
AUDIO_BITRATES = ["64k", "96k", "128k", "160k", "192k", "256k", "320k"]
WIDTHS = ["3840", "2560", "1920", "1280", "854", "640", "480", "320"]
FPS_VALUES = ["60", "50", "30", "25", "24", "15", "12", "10"]

AUDIO_CODECS = {
    "copy": ("copy", ".mka"),
    "mp3": ("libmp3lame", ".mp3"),
    "aac": ("aac", ".m4a"),
    "flac": ("flac", ".flac"),
    "wav": ("pcm_s16le", ".wav"),
    "opus": ("libopus", ".opus"),
    "vorbis": ("libvorbis", ".ogg"),
}

ROTATE_FILTERS = {
    "90 clockwise": "transpose=1",
    "90 counter-clockwise": "transpose=2",
    "180": "transpose=1,transpose=1",
    "flip horizontal": "hflip",
    "flip vertical": "vflip",
}

PRORES_PROFILES = {
    "0 - Proxy": "0",
    "1 - LT": "1",
    "2 - Standard": "2",
    "3 - HQ": "3",
    "4 - 4444": "4",
}


def _float(value: str, default: float) -> float:
    try:
        return float(value)
    except ValueError:
        return default


def _atempo_chain(factor: float) -> str:
    """atempo only accepts 0.5-2.0 per filter in older FFmpeg builds, so chain them."""
    factor = max(factor, 0.01)
    parts: list[float] = []
    while factor > 2.0:
        parts.append(2.0)
        factor /= 2.0
    while factor < 0.5:
        parts.append(0.5)
        factor /= 0.5
    parts.append(round(factor, 4))
    return ",".join(f"atempo={p:g}" for p in parts)


def _escape_filter_path(path: str) -> str:
    """Escape a file path for use inside an FFmpeg filter argument."""
    path = path.replace("\\", "/")
    path = path.replace(":", r"\:").replace("'", r"\'")
    return path


# ---------------------------------------------------------------------------
# Command builders: (input, output, p1, p2) -> list of args (without 'ffmpeg'/'-y')
# ---------------------------------------------------------------------------
def b_remux(i, o, p1, p2):
    return ["-i", i, "-c", "copy", o]


def b_faststart(i, o, p1, p2):
    return ["-i", i, "-c", "copy", "-movflags", "+faststart", o]


def b_x264(i, o, p1, p2):
    return ["-i", i, "-c:v", "libx264", "-crf", p1 or "23", "-preset", p2 or "medium",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", o]


def b_x265(i, o, p1, p2):
    return ["-i", i, "-c:v", "libx265", "-crf", p1 or "28", "-preset", p2 or "medium",
            "-tag:v", "hvc1", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", o]


def b_av1(i, o, p1, p2):
    return ["-i", i, "-c:v", "libsvtav1", "-crf", p1 or "30", "-preset", p2 or "8",
            "-pix_fmt", "yuv420p10le", "-c:a", "aac", "-b:a", "128k", o]


def b_vp9(i, o, p1, p2):
    return ["-i", i, "-c:v", "libvpx-vp9", "-crf", p1 or "31", "-b:v", "0",
            "-cpu-used", p2 or "2", "-row-mt", "1",
            "-c:a", "libopus", "-b:a", "128k", o]


def b_nvenc_h264(i, o, p1, p2):
    return ["-i", i, "-c:v", "h264_nvenc", "-rc", "vbr", "-cq", p1 or "23", "-b:v", "0",
            "-preset", p2 or "p5", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", o]


def b_nvenc_hevc(i, o, p1, p2):
    return ["-i", i, "-c:v", "hevc_nvenc", "-rc", "vbr", "-cq", p1 or "28", "-b:v", "0",
            "-preset", p2 or "p5", "-tag:v", "hvc1", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", o]


def b_prores(i, o, p1, p2):
    profile = PRORES_PROFILES.get(p1, p1 or "3")
    return ["-i", i, "-c:v", "prores_ks", "-profile:v", profile,
            "-pix_fmt", "yuv422p10le", "-c:a", "pcm_s16le", o]


def b_trim_fast(i, o, p1, p2):
    # -ss/-to before -i = fast input seeking (cuts on keyframes with -c copy)
    return ["-ss", p1 or "00:00:00", "-to", p2 or "00:00:10", "-i", i, "-c", "copy", o]


def b_trim_accurate(i, o, p1, p2):
    return ["-ss", p1 or "00:00:00", "-to", p2 or "00:00:10", "-i", i,
            "-c:v", "libx264", "-crf", "20", "-preset", "medium",
            "-c:a", "aac", "-b:a", "160k", o]


def b_resize(i, o, p1, p2):
    return ["-i", i, "-vf", f"scale={p1 or '1280'}:-2",
            "-c:v", "libx264", "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", p2 or "128k", o]


def b_fps(i, o, p1, p2):
    return ["-i", i, "-vf", f"fps={p1 or '30'}",
            "-c:v", "libx264", "-crf", p2 or "23", "-c:a", "copy", o]


def b_speed(i, o, p1, p2):
    f = _float(p1, 1.0) or 1.0
    return ["-i", i, "-vf", f"setpts=PTS/{f:g}", "-af", _atempo_chain(f),
            "-c:v", "libx264", "-crf", "23", "-c:a", "aac", "-b:a", "128k", o]


def b_rotate(i, o, p1, p2):
    vf = ROTATE_FILTERS.get(p1, "transpose=1")
    return ["-i", i, "-vf", vf, "-c:v", "libx264", "-crf", "23", "-c:a", "copy", o]


def b_subtitles(i, o, p1, p2):
    sub = _escape_filter_path(p1 or "subs.srt")
    return ["-i", i, "-vf", f"subtitles='{sub}'",
            "-c:v", "libx264", "-crf", p2 or "23", "-c:a", "copy", o]


def b_extract_audio(i, o, p1, p2):
    name = p1 or "mp3"
    codec, _ = AUDIO_CODECS.get(name, (name, ""))
    cmd = ["-i", i, "-vn", "-c:a", codec]
    if codec in ("libmp3lame", "aac", "libopus", "libvorbis"):
        cmd += ["-b:a", p2 or "192k"]
    cmd.append(o)
    return cmd


def b_mute(i, o, p1, p2):
    return ["-i", i, "-c:v", "copy", "-an", o]


def b_volume(i, o, p1, p2):
    return ["-i", i, "-af", f"volume={p1 or '3'}dB", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", o]


def b_loudnorm(i, o, p1, p2):
    return ["-i", i, "-af", f"loudnorm=I={p1 or '-16'}:TP={p2 or '-1.5'}:LRA=11",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", o]


def b_gif(i, o, p1, p2):
    fps, width = p1 or "12", p2 or "480"
    vf = (f"fps={fps},scale={width}:-1:flags=lanczos,split[s0][s1];"
          "[s0]palettegen[p];[s1][p]paletteuse")
    return ["-i", i, "-vf", vf, "-loop", "0", o]


def b_frames(i, o, p1, p2):
    fmt = p2 or "png"
    if "%" not in o:  # image sequence needs a numbered pattern
        base, _ = os.path.splitext(o)
        o = f"{base}_%04d.{fmt}"
    cmd = ["-i", i, "-vf", f"fps={p1 or '1'}"]
    if fmt == "jpg":
        cmd += ["-q:v", "2"]
    cmd.append(o)
    return cmd


def b_thumbnail(i, o, p1, p2):
    return ["-ss", p1 or "00:00:05", "-i", i, "-frames:v", "1", "-q:v", "2", o]


# ---------------------------------------------------------------------------
# Glitch / low-quality builders
# ---------------------------------------------------------------------------
EVEN = "scale=trunc(iw/2)*2:trunc(ih/2)*2"  # libx264 + yuv420p needs even dimensions


def _x264_tail(crf: str = "20") -> list[str]:
    return ["-c:v", "libx264", "-crf", crf, "-preset", "medium",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k"]


def b_glitch_bitstream(i, o, p1, p2):
    # Re-encode to MPEG-4, then randomly corrupt bytes / drop packets in the stream.
    bsf = f"noise=amount={p1 or '2000'}"
    if p2 and p2 != "0":
        bsf += f":dropamount={p2}"
    return ["-i", i, "-c:v", "mpeg4", "-q:v", "4", "-bsf:v", bsf,
            "-c:a", "libmp3lame", "-b:a", "128k", o]


def b_glitch_rgbshift(i, o, p1, p2):
    n = int(_float(p1, 8))
    return ["-i", i, "-vf", f"rgbashift=rh={-n}:bh={n},format=yuv420p"] + _x264_tail() + [o]


def b_glitch_ghost(i, o, p1, p2):
    n = max(2, int(_float(p1, 5)))
    return ["-i", i, "-vf", f"tmix=frames={n},format=yuv420p"] + _x264_tail() + [o]


def b_glitch_pixelate(i, o, p1, p2):
    n = max(1, int(_float(p1, 8)))
    vf = (f"scale=iw/{n}:ih/{n}:flags=neighbor,"
          f"scale=iw*{n}:ih*{n}:flags=neighbor,{EVEN}")
    return ["-i", i, "-vf", vf] + _x264_tail() + [o]


def b_glitch_hue(i, o, p1, p2):
    period = _float(p1, 5) or 5
    sat = p2 or "1.5"
    return ["-i", i, "-vf", f"hue=h=360*t/{period:g}:s={sat},format=yuv420p"] + _x264_tail() + [o]


def b_glitch_vhs(i, o, p1, p2):
    noise = p1 or "20"
    sigma = p2 or "1"
    vf = (f"noise=alls={noise}:allf=t+u,rgbashift=rh=-3:bh=3,"
          f"gblur=sigma={sigma},eq=saturation=1.3:contrast=1.1,format=yuv420p")
    return ["-i", i, "-vf", vf] + _x264_tail("23") + [o]


def b_glitch_jitter(i, o, p1, p2):
    n = max(1, int(_float(p1, 10)))
    d = 2 * n
    vf = (f"crop=iw-{d}:ih-{d}:{n}+(random(1)-0.5)*{d}:{n}+(random(2)-0.5)*{d},"
          f"scale=iw+{d}:ih+{d},{EVEN}")
    return ["-i", i, "-vf", vf] + _x264_tail() + [o]


def _bitcrush_af(bits, hold) -> str:
    """Bit-depth + sample-rate reduction using plain math (aeval).

    Replaces FFmpeg's 'acrusher', which can emit NaN on some builds/inputs and make the
    AAC encoder fail. This version clamps its output, so it can't produce NaN/Inf.
    Works on stereo (mono input is upmixed).
    """
    levels = 2 ** (max(1, min(16, int(_float(str(bits), 6)))) - 1)
    hold = max(1, int(_float(str(hold), 4)))
    exprs = []
    for ch in (0, 1):
        if hold > 1:
            sample = f"st(0,if(eq(mod(n,{hold}),0),val({ch}),ld(0)));"
        else:
            sample = f"st(0,val({ch}));"
        exprs.append(f"{sample}max(-1,min(1,floor(ld(0)*{levels}+0.5)/{levels}))")
    return ("aformat=sample_fmts=fltp:channel_layouts=stereo,"
            f"aeval=exprs='{'|'.join(exprs)}':c=same")


def b_glitch_bitcrush(i, o, p1, p2):
    af = _bitcrush_af(p1 or "6", p2 or "4")
    return ["-i", i, "-af", af, "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", o]


def b_glitch_pitch(i, o, p1, p2):
    f = _float(p1, 1.5) or 1.5
    af = f"aresample=44100,asetrate=44100*{f:g},aresample=44100"
    return ["-i", i, "-vf", f"setpts=PTS/{f:g}", "-af", af] + _x264_tail("23") + [o]


def b_glitch_reverse(i, o, p1, p2):
    return ["-i", i, "-vf", "reverse", "-af", "areverse"] + _x264_tail("23") + [o]


def b_lq_potato(i, o, p1, p2):
    return ["-i", i, "-vf", f"scale=-2:{p1 or '240'},fps=12",
            "-c:v", "libx264", "-crf", p2 or "40", "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "32k", "-ar", "16000", "-ac", "1", o]


def b_lq_deepfried(i, o, p1, p2):
    vf = (f"scale=iw/3:ih/3,eq=contrast={p1 or '2'}:saturation=3,"
          "unsharp=7:7:2.5,noise=alls=20:allf=t,"
          f"scale=iw*3:ih*3:flags=neighbor,{EVEN}")
    return ["-i", i, "-vf", vf,
            "-c:v", "libx264", "-crf", p2 or "45", "-preset", "veryfast",
            "-pix_fmt", "yuv420p",
            "-af", _bitcrush_af(8, 3) + ",volume=6dB,alimiter=limit=1",
            "-c:a", "aac", "-b:a", "64k", o]


def b_lq_bitrate(i, o, p1, p2):
    v = max(10, int(_float(p1, 150)))
    return ["-i", i, "-c:v", "libx264", "-b:v", f"{v}k", "-maxrate", f"{v}k",
            "-bufsize", f"{2 * v}k", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", p2 or "24k", o]


def b_lq_retro(i, o, p1, p2):
    vf = f"scale=-2:{p1 or '240'}:flags=neighbor,fps={p2 or '15'},format=rgb8,format=yuv420p"
    return ["-i", i, "-vf", vf, "-c:v", "libx264", "-crf", "28",
            "-c:a", "aac", "-b:a", "64k", o]


def b_lq_mjpeg(i, o, p1, p2):
    cmd = ["-i", i]
    if p2:
        cmd += ["-vf", f"scale=-2:{p2}"]
    cmd += ["-c:v", "mjpeg", "-q:v", p1 or "25",
            "-c:a", "libmp3lame", "-b:a", "64k", o]
    return cmd


def b_lq_audiocrush(i, o, p1, p2):
    sr = max(8000, int(_float(p1, 8000)))
    lp = min(3400, int(sr * 0.45))
    af = f"aresample={sr},highpass=f=300,lowpass=f={lp}"
    return ["-i", i, "-c:v", "copy", "-af", af, "-ar", str(sr), "-ac", "1",
            "-c:a", "aac", "-b:a", p2 or "24k", o]


# ---------------------------------------------------------------------------
# Image spin GIF (Pillow): flat 2D spin and thick "slab" spin, transparency aware
# ---------------------------------------------------------------------------
MAX_PARAMS = 12  # most parameter fields any action can show

IMAGE_TYPES = [
    ("Images", "*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tif *.tiff"),
    ("All files", "*.*"),
]

SPIN_AXES = {"Y (turn around)": "Y", "X (flip over)": "X", "Z (spin in place)": "Z"}
PERSPECTIVES = {"None": None, "Weak": 8000.0, "Medium": 4000.0, "Strong": 2200.0}
NAMED_COLORS = {
    "gold": (212, 175, 55), "silver": (192, 192, 192), "bronze": (176, 141, 87),
    "white": (255, 255, 255), "black": (0, 0, 0),
}


def _parse_color(text: str):
    """'gold', '#ff8800' or 'f80' -> (r, g, b); None if not a color (e.g. 'auto')."""
    t = (text or "").strip().lower()
    if t in NAMED_COLORS:
        return NAMED_COLORS[t]
    t = t.lstrip("#")
    if len(t) == 3:
        t = "".join(c * 2 for c in t)
    if len(t) == 6:
        try:
            return tuple(int(t[n:n + 2], 16) for n in (0, 2, 4))
        except ValueError:
            return None
    return None


def _rotate(pt, ang, axis):
    x, y, z = pt
    c, s = math.cos(ang), math.sin(ang)
    if axis == "Y":
        return (x * c + z * s, y, -x * s + z * c)
    if axis == "X":
        return (x, y * c - z * s, y * s + z * c)
    return (x * c - y * s, x * s + y * c, z)


def _project(pt, dist):
    x, y, z = pt
    s = 1.0 if dist is None else dist / (dist - z)
    return (x * s, y * s)


def _persp_coeffs(dst, src):
    """PIL PERSPECTIVE coefficients mapping output points (dst) back to input points (src)."""
    n = 8
    m = []
    for (X, Y), (x, y) in zip(dst, src):
        m.append([X, Y, 1, 0, 0, 0, -x * X, -x * Y, x])
        m.append([0, 0, 0, X, Y, 1, -y * X, -y * Y, y])
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-9:
            return None
        m[c], m[p] = m[p], m[c]
        piv = m[c][c]
        m[c] = [v / piv for v in m[c]]
        for r in range(n):
            if r != c and m[r][c] != 0:
                f = m[r][c]
                m[r] = [rv - f * cv for rv, cv in zip(m[r], m[c])]
    return [m[i][n] for i in range(n)]


def _quad_area(q):
    a = 0.0
    for i in range(4):
        x1, y1 = q[i]
        x2, y2 = q[(i + 1) % 4]
        a += x1 * y2 - x2 * y1
    return abs(a) / 2.0


def render_spin_gif(inp, out, opts, log, stopped):
    """Render a spinning GIF from a still image. Returns True on success."""
    try:
        from PIL import Image
    except ImportError:
        log("[Error] This action needs Pillow. Install it with:  pip install pillow\n")
        return False

    RES = getattr(Image, "Resampling", Image)
    TRN = getattr(Image, "Transpose", Image)
    DITH = getattr(Image, "Dither", Image)

    axis = SPIN_AXES.get(opts.get("axis", ""), "Y")
    sign = -1.0 if opts.get("direction", "").lower().startswith("counter") else 1.0
    n_frames = max(4, min(240, int(_float(opts.get("frames", "36"), 36))))
    delay = max(10, int(_float(opts.get("delay", "40"), 40)))
    size = max(32, min(1024, int(_float(opts.get("size", "256"), 256))))
    dist = PERSPECTIVES.get(opts.get("perspective", "Medium"))
    back_same = opts.get("back", "").lower().startswith("same")
    bg_text = opts.get("bg", "transparent").strip().lower()
    bg = None if bg_text in ("", "transparent") else _parse_color(bg_text)
    thr = max(1, min(254, int(_float(opts.get("alpha", "128"), 128))))
    dither = DITH.FLOYDSTEINBERG if "floyd" in opts.get("dither", "").lower() else DITH.NONE
    thick_units = max(0.0, _float(opts.get("thickness", "0"), 0.0)) / 100.0 * 1000.0
    thick = thick_units > 0

    try:
        img = Image.open(inp)
        img.load()
        img = img.convert("RGBA")
    except Exception as exc:
        log(f"[Error] Could not open image: {exc}\n")
        return False
    if max(img.size) > 2048:
        s = 2048 / max(img.size)
        img = img.resize((max(1, round(img.width * s)), max(1, round(img.height * s))), RES.LANCZOS)

    # ---- edge color (auto = darkened alpha-weighted average of the image) ----
    edge = _parse_color(opts.get("edge", "auto"))
    if edge is None:
        data = img.resize((16, 16), RES.BILINEAR).tobytes()
        tot = r = g = b = 0
        for i in range(0, len(data), 4):
            a = data[i + 3]
            tot += a
            r += data[i] * a
            g += data[i + 1] * a
            b += data[i + 2] * a
        edge = (128, 128, 128) if tot == 0 else tuple(int(c / tot * 0.7) for c in (r, g, b))

    # ---- geometry in abstract units: longest image side = 1000 ----
    m = max(img.size)
    wu, hu = img.width * 1000.0 / m, img.height * 1000.0 / m
    corners = [(-wu / 2, -hu / 2), (wu / 2, -hu / 2), (wu / 2, hu / 2), (-wu / 2, hu / 2)]
    angles = [sign * 2 * math.pi * k / n_frames for k in range(n_frames)]

    min_cos = 0.01 if thick else 0.03

    def avoid_edge_on(a):  # exactly edge-on collapses to nothing; keep a thin sliver instead
        c = math.cos(a)
        if abs(c) < min_cos:
            c = math.copysign(min_cos, c if c != 0 else 1.0)
            return math.atan2(math.sin(a), c)
        return a

    if axis != "Z":
        angles = [avoid_edge_on(a) for a in angles]

    # ---- pass 1: size so every frame fits inside the canvas ----
    zs_ext = [thick_units / 2, -thick_units / 2] if thick else [0.0]
    max_ext = 1e-6
    for ang in angles:
        for z in zs_ext:
            for cx, cy in corners:
                X, Y = _project(_rotate((cx, cy, z), ang, axis), dist)
                max_ext = max(max_ext, abs(X), abs(Y))
    px_per_unit = (size / 2.0 * 0.96) / max_ext
    ss = 3 if (size <= 320 and not thick) else 2  # supersampling for smooth edges
    u = px_per_unit * ss
    canvas_px = size * ss
    ctr = canvas_px / 2.0

    # ---- textures ----
    tw, th = max(2, round(wu * u)), max(2, round(hu * u))
    front = img.resize((tw, th), RES.LANCZOS)
    if axis == "Y":
        back = front.transpose(TRN.FLIP_LEFT_RIGHT) if back_same else front
    elif axis == "X":
        back = front.transpose(TRN.FLIP_TOP_BOTTOM) if back_same else front
    else:
        back = front

    PAD = 2

    def prep(tex):
        """Bleed edge color into fully transparent pixels and pad, so warping has no dark halos."""
        alpha = tex.getchannel("A")
        mask = alpha.point(lambda a: 255 if a > 0 else 0)
        rgb = Image.composite(tex.convert("RGB"), Image.new("RGB", tex.size, edge), mask).convert("RGBA")
        rgb.putalpha(alpha)
        padded = Image.new("RGBA", (tex.width + 2 * PAD, tex.height + 2 * PAD), edge + (0,))
        padded.paste(rgb, (PAD, PAD))
        return padded

    front_p, back_p = prep(front), prep(back)
    sil = Image.new("RGBA", front.size, edge + (255,))
    sil.putalpha(front.getchannel("A"))
    sil_p = prep(sil)

    if thick:
        n_layers = max(2, min(120, int(thick_units * u / 1.5) + 2))
        zs = [thick_units / 2 - thick_units * i / (n_layers - 1) for i in range(n_layers)]
    else:
        zs = [0.0]

    def make_piece(job):
        src, quad = job
        if _quad_area(quad) < 1.0:
            return None
        xs, ys = [p[0] for p in quad], [p[1] for p in quad]
        x0, y0 = max(0, int(math.floor(min(xs))) - 1), max(0, int(math.floor(min(ys))) - 1)
        x1, y1 = min(canvas_px, int(math.ceil(max(xs))) + 1), min(canvas_px, int(math.ceil(max(ys))) + 1)
        if x1 <= x0 or y1 <= y0:
            return None
        dst = [(px - x0, py - y0) for px, py in quad]
        srcq = [(PAD, PAD), (PAD + tw, PAD), (PAD + tw, PAD + th), (PAD, PAD + th)]
        co = _persp_coeffs(dst, srcq)
        if co is None:
            return None
        method = RES.BILINEAR if src is sil_p else RES.BICUBIC  # side layers are flat color
        piece = src.transform((x1 - x0, y1 - y0), Image.PERSPECTIVE, co, method)
        return (x0, y0, piece)

    pool = ThreadPoolExecutor(max_workers=max(2, min(8, os.cpu_count() or 2)))

    log(f"Rendering {n_frames} frames at {size}x{size}px "
        f"({'thick' if thick else 'flat'}, {len(zs)} layer(s)/frame)...\n")
    frames = []
    for fi, ang in enumerate(angles):
        if stopped():
            pool.shutdown(wait=False)
            return False
        canvas = Image.new("RGBA", (canvas_px, canvas_px), (0, 0, 0, 0))
        order = sorted((_rotate((0, 0, z), ang, axis)[2], i, z) for i, z in enumerate(zs))
        facing_front = _rotate((0, 0, 1), ang, axis)[2] >= 0
        jobs = []
        for _, i, z in order:  # far -> near
            if thick:
                src = front_p if i == 0 else (back_p if i == len(zs) - 1 else sil_p)
            else:
                src = front_p if facing_front else back_p
            quad = []
            for cx, cy in corners:
                px, py = _project(_rotate((cx, cy, z), ang, axis), dist)
                quad.append((ctr + px * u, ctr + py * u))
            jobs.append((src, quad))
        for res in pool.map(make_piece, jobs):  # warp in parallel, composite far -> near
            if res is not None:
                canvas.alpha_composite(res[2], (res[0], res[1]))
        small = canvas.resize((size, size), RES.LANCZOS)
        if bg is not None:
            small = Image.alpha_composite(Image.new("RGBA", small.size, bg + (255,)), small)
        frames.append(small)
        if (fi + 1) % 6 == 0 or fi + 1 == n_frames:
            log(f"  frame {fi + 1}/{n_frames}\n")

    pool.shutdown(wait=True)

    # ---- GIF: one shared palette; palette index 255 = transparent ----
    transparent = bg is None
    fill = edge if transparent else (0, 0, 0)

    def flat_rgb(f):
        if transparent:
            return Image.alpha_composite(Image.new("RGBA", f.size, fill + (255,)), f).convert("RGB")
        return f.convert("RGB")

    step = max(1, len(frames) // 24)
    sample = [flat_rgb(f).resize((max(1, size // 2), max(1, size // 2)), RES.BILINEAR) for f in frames[::step]]
    mosaic = Image.new("RGB", (sample[0].width, sample[0].height * len(sample)))
    for n, s in enumerate(sample):
        mosaic.paste(s, (0, n * s.height))
    pal = mosaic.quantize(colors=255 if transparent else 256)
    if transparent:
        pal.putpalette(pal.getpalette()[: 255 * 3])

    out_frames = []
    for f in frames:
        q = flat_rgb(f).quantize(palette=pal, dither=dither)
        if transparent:
            q.paste(255, mask=f.getchannel("A").point(lambda a: 255 if a < thr else 0))
        out_frames.append(q)

    save_kw = dict(format="GIF", save_all=True, append_images=out_frames[1:], duration=delay,
                   loop=0, disposal=2, optimize=False)
    if transparent:
        save_kw["transparency"] = 255
    out_frames[0].save(out, **save_kw)
    try:
        kb = os.path.getsize(out) / 1024
        log(f"Saved {out} ({kb:.0f} KB, {n_frames} frames, {delay} ms/frame)\n")
    except OSError:
        pass
    return True


def _spin_spec(thick: bool) -> dict:
    items = [
        ("axis", "Spin axis:", "Y (turn around)", list(SPIN_AXES)),
        ("direction", "Direction:", "Clockwise", ["Clockwise", "Counter-clockwise"]),
        ("frames", "Frames:", "36", ["12", "24", "36", "48", "60", "72", "90"]),
        ("delay", "Frame delay (ms):", "40", ["20", "30", "40", "50", "70", "100"]),
        ("size", "Size (px):", "256", ["64", "128", "192", "256", "320", "384", "512"]),
    ]
    if thick:
        items += [
            ("thickness", "Thickness (% of size):", "8", ["2", "4", "8", "12", "16", "25"]),
            ("edge", "Edge color:", "Auto", ["Auto", "Gold", "Silver", "Bronze", "White", "Black", "#ff8800"]),
        ]
    items += [
        ("perspective", "Perspective:", "Medium", list(PERSPECTIVES)),
        ("back", "Back face:", "Same as front (double-sided)",
         ["Same as front (double-sided)", "Mirrored (see-through)"]),
        ("bg", "Background:", "Transparent", ["Transparent", "White", "Black", "#00ff00"]),
        ("alpha", "Alpha cutoff (1-254):", "128", ["32", "64", "128", "192", "224"]),
        ("dither", "Dither:", "None", ["None", "Floyd-Steinberg"]),
    ]
    return {
        "p1": items[0][1:], "p2": items[1][1:],
        "extra": [it[1:] for it in items[2:]],
        "keys": [it[0] for it in items],
        "python": render_spin_gif,
        "ext": ".gif",
    }


def _spec_params(spec: dict) -> list:
    return [spec.get("p1"), spec.get("p2")] + list(spec.get("extra", []))


# ---------------------------------------------------------------------------
# Action table
#   p1 / p2: (label, default, list_of_choices or None)  -- or None if unused
#   ext: default output extension (string, or callable(p1, p2) -> string)
# ---------------------------------------------------------------------------
ACTIONS: dict[str, dict] = {
    # ---- Convert / Compress ----
    "Compress - H.264 (x264)": {
        "p1": ("CRF (18-28):", "23", ["18", "20", "23", "26", "28"]),
        "p2": ("Preset:", "medium", X264_PRESETS),
        "ext": ".mp4", "build": b_x264,
        "hint": "Most compatible. Lower CRF = better quality / larger file.",
    },
    "Compress - H.265 (x265)": {
        "p1": ("CRF (22-32):", "28", ["22", "24", "26", "28", "30", "32"]),
        "p2": ("Preset:", "medium", X264_PRESETS),
        "ext": ".mp4", "build": b_x265,
        "hint": "~40% smaller than H.264 at similar quality; slower to encode.",
    },
    "Compress - AV1 (SVT-AV1)": {
        "p1": ("CRF (20-45):", "30", ["20", "25", "30", "35", "40", "45"]),
        "p2": ("Preset (0-13):", "8", [str(n) for n in range(0, 14)]),
        "ext": ".mp4", "build": b_av1,
        "hint": "Needs FFmpeg built with libsvtav1. Higher preset = faster.",
    },
    "Compress - VP9 (WebM)": {
        "p1": ("CRF (15-40):", "31", ["20", "25", "31", "35", "40"]),
        "p2": ("CPU-used (0-5):", "2", ["0", "1", "2", "3", "4", "5"]),
        "ext": ".webm", "build": b_vp9,
        "hint": "Web-friendly WebM with Opus audio. Higher cpu-used = faster.",
    },
    "Compress - H.264 (NVIDIA NVENC)": {
        "p1": ("CQ (15-30):", "23", ["18", "20", "23", "26", "28"]),
        "p2": ("Preset (p1-p7):", "p5", [f"p{n}" for n in range(1, 8)]),
        "ext": ".mp4", "build": b_nvenc_h264,
        "hint": "GPU encode (NVIDIA only). p1 = fastest, p7 = best quality.",
    },
    "Compress - H.265 (NVIDIA NVENC)": {
        "p1": ("CQ (18-34):", "28", ["20", "24", "28", "30", "32"]),
        "p2": ("Preset (p1-p7):", "p5", [f"p{n}" for n in range(1, 8)]),
        "ext": ".mp4", "build": b_nvenc_hevc,
        "hint": "GPU HEVC encode (NVIDIA only).",
    },
    "Convert - ProRes (editing)": {
        "p1": ("Profile:", "3 - HQ", list(PRORES_PROFILES)),
        "p2": None,
        "ext": ".mov", "build": b_prores,
        "hint": "Large, edit-friendly intermediate codec for video editors.",
    },
    "Remux (Copy Streams)": {
        "p1": None, "p2": None,
        "ext": ".mp4", "build": b_remux,
        "hint": "Change container (e.g. MKV -> MP4) with no re-encoding.",
    },
    "Web Optimize (Faststart)": {
        "p1": None, "p2": None,
        "ext": ".mp4", "build": b_faststart,
        "hint": "Moves MP4 metadata to the front so it starts playing before downloading fully.",
    },
    # ---- Edit ----
    "Trim - Fast (Copy)": {
        "p1": ("Start (-ss):", "00:00:10", ["00:00:00", "00:00:10", "00:00:30", "00:01:00"]),
        "p2": ("End (-to):", "00:00:30", ["00:00:10", "00:00:30", "00:01:00", "00:05:00"]),
        "ext": ".mp4", "build": b_trim_fast,
        "hint": "No re-encode (instant), but cuts snap to the nearest keyframe.",
    },
    "Trim - Accurate (Re-encode)": {
        "p1": ("Start (-ss):", "00:00:10", ["00:00:00", "00:00:10", "00:00:30", "00:01:00"]),
        "p2": ("End (-to):", "00:00:30", ["00:00:10", "00:00:30", "00:01:00", "00:05:00"]),
        "ext": ".mp4", "build": b_trim_accurate,
        "hint": "Frame-accurate cut; re-encodes the clip.",
    },
    "Resize Video": {
        "p1": ("Width (px):", "1280", WIDTHS),
        "p2": ("Audio Bitrate:", "128k", AUDIO_BITRATES),
        "ext": ".mp4", "build": b_resize,
        "hint": "Height is calculated automatically to keep the aspect ratio.",
    },
    "Change Frame Rate": {
        "p1": ("FPS:", "30", FPS_VALUES),
        "p2": ("CRF:", "23", ["18", "20", "23", "26", "28"]),
        "ext": ".mp4", "build": b_fps,
        "hint": "Re-encodes video at a new frame rate.",
    },
    "Change Speed": {
        "p1": ("Speed factor:", "2", ["0.25", "0.5", "0.75", "1.25", "1.5", "2", "3", "4"]),
        "p2": None,
        "ext": ".mp4", "build": b_speed,
        "hint": "Below 1 = slow motion, above 1 = faster. Audio pitch is preserved.",
    },
    "Rotate / Flip": {
        "p1": ("Transform:", "90 clockwise", list(ROTATE_FILTERS)),
        "p2": None,
        "ext": ".mp4", "build": b_rotate,
        "hint": "Rotates or mirrors the video (audio is copied).",
    },
    "Burn-in Subtitles": {
        "p1": ("Subtitle file:", "subs.srt", None),
        "p2": ("CRF:", "23", ["18", "20", "23", "26", "28"]),
        "ext": ".mp4", "build": b_subtitles,
        "hint": "Hard-codes an .srt/.ass file into the picture. Type the full path.",
    },
    # ---- Audio ----
    "Extract Audio": {
        "p1": ("Audio Codec:", "mp3", list(AUDIO_CODECS)),
        "p2": ("Bitrate (if enc):", "192k", AUDIO_BITRATES),
        "ext": lambda p1, p2: AUDIO_CODECS.get(p1, (None, ".mka"))[1],
        "build": b_extract_audio,
        "hint": "'copy' keeps the original audio untouched; pick the output extension to match it.",
    },
    "Remove Audio (Mute)": {
        "p1": None, "p2": None,
        "ext": ".mp4", "build": b_mute,
        "hint": "Strips all audio tracks; video is copied.",
    },
    "Adjust Volume (dB)": {
        "p1": ("Gain (dB):", "3", ["-10", "-6", "-3", "3", "6", "10"]),
        "p2": None,
        "ext": ".mp4", "build": b_volume,
        "hint": "Positive = louder, negative = quieter.",
    },
    "Normalize Audio (loudnorm)": {
        "p1": ("Target LUFS:", "-16", ["-24", "-23", "-18", "-16", "-14"]),
        "p2": ("True peak (dB):", "-1.5", ["-3", "-2", "-1.5", "-1"]),
        "ext": ".mp4", "build": b_loudnorm,
        "hint": "Single-pass EBU R128 loudness normalization.",
    },
    # ---- Glitch ----
    "Glitch - Bitstream Corruption": {
        "p1": ("Corruption (lower=more):", "2000", ["200", "500", "1000", "2000", "5000", "20000"]),
        "p2": ("Drop packets (1 in N):", "", ["", "20", "50", "100", "500"]),
        "ext": ".avi", "build": b_glitch_bitstream,
        "hint": "Randomly corrupts the video data for real broken-file artifacts. "
                "Very low values may not play in every player (try VLC/mpv).",
    },
    "Glitch - RGB Shift (Chromatic)": {
        "p1": ("Shift (px):", "8", ["2", "4", "8", "16", "32", "64"]),
        "p2": None,
        "ext": ".mp4", "build": b_glitch_rgbshift,
        "hint": "Splits red and blue channels apart for a chromatic aberration look.",
    },
    "Glitch - Ghost Trails (Frame Blend)": {
        "p1": ("Frames blended:", "5", ["2", "3", "5", "8", "12", "20"]),
        "p2": None,
        "ext": ".mp4", "build": b_glitch_ghost,
        "hint": "Blends consecutive frames into smeary motion trails.",
    },
    "Glitch - Pixelate": {
        "p1": ("Block size (px):", "8", ["2", "4", "8", "16", "32", "64"]),
        "p2": None,
        "ext": ".mp4", "build": b_glitch_pixelate,
        "hint": "Chunky mosaic pixels (hard-edged, no smoothing).",
    },
    "Glitch - Hue Cycle (Psychedelic)": {
        "p1": ("Cycle (seconds):", "5", ["1", "2", "5", "10"]),
        "p2": ("Saturation:", "1.5", ["1", "1.5", "2", "3"]),
        "ext": ".mp4", "build": b_glitch_hue,
        "hint": "Colors continuously rotate around the color wheel.",
    },
    "Glitch - VHS / Analog Noise": {
        "p1": ("Noise (5-60):", "20", ["5", "10", "20", "30", "40", "60"]),
        "p2": ("Blur (sigma):", "1", ["0.5", "1", "2", "3"]),
        "ext": ".mp4", "build": b_glitch_vhs,
        "hint": "Grain, soft blur, color fringing and punchy saturation like old tape.",
    },
    "Glitch - Camera Shake / Jitter": {
        "p1": ("Shake (px):", "10", ["3", "5", "10", "20", "40"]),
        "p2": None,
        "ext": ".mp4", "build": b_glitch_jitter,
        "hint": "Random per-frame position jitter (slightly crops the edges).",
    },
    "Glitch - Audio Bitcrush": {
        "p1": ("Bit depth (1-16):", "6", ["1", "2", "4", "6", "8", "12"]),
        "p2": ("Sample reduction:", "4", ["1", "2", "4", "8", "16", "32", "64"]),
        "ext": ".mp4", "build": b_glitch_bitcrush,
        "hint": "Crunchy lo-fi digital audio. Lower bits / higher reduction = harsher.",
    },
    "Glitch - Chipmunk / Demon (Pitch+Speed)": {
        "p1": ("Pitch + speed:", "1.5", ["0.5", "0.75", "1.25", "1.5", "2", "3"]),
        "p2": None,
        "ext": ".mp4", "build": b_glitch_pitch,
        "hint": "Above 1 = chipmunk and faster, below 1 = deep demon and slower.",
    },
    "Glitch - Reverse Video + Audio": {
        "p1": None, "p2": None,
        "ext": ".mp4", "build": b_glitch_reverse,
        "hint": "Plays everything backwards. Loads the whole clip into RAM, so use short clips.",
    },
    # ---- Low quality ----
    "Low Quality - Potato (Crushed Video)": {
        "p1": ("Height (px):", "240", ["144", "240", "360", "480"]),
        "p2": ("CRF (35-51):", "40", ["35", "40", "45", "51"]),
        "ext": ".mp4", "build": b_lq_potato,
        "hint": "Tiny resolution, 12 fps, heavy compression and mono 16 kHz audio.",
    },
    "Low Quality - Deep Fried": {
        "p1": ("Contrast:", "2", ["1.5", "2", "2.5", "3", "4"]),
        "p2": ("CRF (35-51):", "45", ["35", "40", "45", "51"]),
        "ext": ".mp4", "build": b_lq_deepfried,
        "hint": "Meme-style: blown-out colors, over-sharpening, noise, blocky and distorted audio.",
    },
    "Low Quality - Bitrate Starved": {
        "p1": ("Video kbps:", "150", ["30", "50", "100", "150", "300", "500"]),
        "p2": ("Audio bitrate:", "24k", ["8k", "16k", "24k", "32k", "64k"]),
        "ext": ".mp4", "build": b_lq_bitrate,
        "hint": "Forces a tiny bitrate at full resolution for smeared, blocky compression.",
    },
    "Low Quality - Retro 8-bit Color": {
        "p1": ("Height (px):", "240", ["120", "180", "240", "360"]),
        "p2": ("FPS:", "15", ["8", "10", "12", "15", "24"]),
        "ext": ".mp4", "build": b_lq_retro,
        "hint": "Crushes colors to 256 (3-3-2 RGB) with pixelated scaling.",
    },
    "Low Quality - MJPEG Artifacts": {
        "p1": ("JPEG quality (2-31):", "25", ["10", "15", "20", "25", "31"]),
        "p2": ("Height (px, optional):", "", ["", "480", "360", "240"]),
        "ext": ".avi", "build": b_lq_mjpeg,
        "hint": "Every frame becomes a bad JPEG. Higher number = worse quality.",
    },
    "Low Quality - Audio Crush (Telephone)": {
        "p1": ("Sample rate (Hz):", "8000", ["8000", "11025", "16000", "22050"]),
        "p2": ("Audio bitrate:", "24k", ["8k", "16k", "24k", "32k", "64k"]),
        "ext": ".mp4", "build": b_lq_audiocrush,
        "hint": "Narrow-band, mono 'phone call' sound. Video is copied untouched.",
    },
    # ---- Images ----
    "Video to GIF": {
        "p1": ("FPS:", "12", ["8", "10", "12", "15", "20"]),
        "p2": ("Width (px):", "480", ["320", "480", "640", "800"]),
        "ext": ".gif", "build": b_gif,
        "hint": "Uses a generated palette for much better colors.",
    },
    "Extract Frames (Images)": {
        "p1": ("Frames/sec:", "1", ["0.1", "0.5", "1", "2", "5", "10", "24"]),
        "p2": ("Format:", "png", ["png", "jpg"]),
        "ext": lambda p1, p2: "." + (p2 or "png"),
        "build": b_frames,
        "hint": "Saves numbered images (name_0001.png, ...). Output is auto-numbered.",
    },
    "Extract Thumbnail": {
        "p1": ("Time (-ss):", "00:00:05", ["00:00:01", "00:00:05", "00:00:10", "00:00:30"]),
        "p2": None,
        "ext": ".jpg", "build": b_thumbnail,
        "hint": "Grabs a single frame at the given timestamp.",
    },
    # ---- Image spin (Pillow) ----
    "Image - 2D Spin to GIF (flat)": {
        **_spin_spec(False),
        "hint": "Input: a PNG/JPG image. Spins the flat image like a card or sticker. "
                "PNG transparency is kept. Needs: pip install pillow",
    },
    "Image - 2D Thick Spin to GIF": {
        **_spin_spec(True),
        "hint": "Input: a PNG/JPG image. Spins the image as a solid slab with visible thickness "
                "and a colored edge (like a coin or acrylic charm). PNG transparency is kept.",
    },
}

DEFAULT_ACTION = "Compress - H.264 (x264)"


# ---------------------------------------------------------------------------
# Command-line entry point: runs one Pillow ("python") action in its own process, so a heavy render can be
# stopped or timed out without touching the web server.   usage: python ffmpeg_tools.py '<json job>'
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import json
    import sys

    job = json.loads(sys.argv[1])

    def _log(msg: str) -> None:
        sys.stdout.write(msg)
        sys.stdout.flush()

    ok = ACTIONS[job["action"]]["python"](job["inp"], job["out"], job["opts"], _log, lambda: False)
    sys.exit(0 if ok else 1)
