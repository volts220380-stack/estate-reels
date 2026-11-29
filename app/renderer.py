"""Turns still property photos into a cinematic vertical video.

Every frame is drawn in Python with Pillow (sub-pixel affine transforms, so
camera moves are perfectly smooth) and piped as raw RGB into ffmpeg, which
encodes H.264 and mixes in optional music.
"""

from __future__ import annotations

import math
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

MOTIONS = {
    "auto": "pick automatically from the photo's shape",
    "push_in": "slow zoom towards the centre",
    "pull_out": "slow zoom out from the centre",
    "pan_left": "camera slides to the left",
    "pan_right": "camera slides to the right",
    "tilt_up": "camera rises (good for tall rooms, staircases, facades)",
    "tilt_down": "camera lowers",
    "push_in_left": "zoom in while drifting left",
    "push_in_right": "zoom in while drifting right",
    "static": "no movement",
}

RESAMPLE = Image.BICUBIC if os.environ.get("RESAMPLE") == "bicubic" else Image.BILINEAR

QUALITY = {"fullhd": (1080, 1920), "hd": (720, 1280)}

FONT_CANDIDATES = {
    "bold": [
        "/usr/share/fonts/opentype/inter/InterDisplay-Bold.otf",
        "/usr/share/fonts/opentype/inter/Inter-Bold.otf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ],
    "regular": [
        "/usr/share/fonts/opentype/inter/Inter-Regular.otf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ],
}


def _font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    env = os.environ.get(f"FONT_{kind.upper()}")
    for path in ([env] if env else []) + FONT_CANDIDATES[kind]:
        if path and os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default(size)


@dataclass
class Shot:
    path: str
    motion: str = "auto"
    caption: str = ""
    weight: float = 1.0  # relative share of the total duration


@dataclass
class RenderSpec:
    shots: list[Shot]
    out_path: str
    duration: float = 14.0
    transition: float = 0.6
    fps: int = 30
    quality: str = "fullhd"
    title: str = ""
    subtitle: str = ""
    outro_title: str = ""
    outro_subtitle: str = ""
    music_path: str | None = None
    music_volume: float = 0.8
    framing: str = "fit"  # "fit" = whole photo + blurred backdrop, "fill" = crop to fill
    extra: dict = field(default_factory=dict)


def _ease(t: float) -> float:
    return 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, t)))


def _resolve_auto(motions: list[str], images: list[Image.Image], W: int, H: int) -> list[str]:
    """Alternate pleasant moves so neighbouring shots never repeat."""
    out: list[str] = []
    side = 0
    for m, img in zip(motions, images):
        if m not in MOTIONS:
            m = "auto"
        if m == "auto":
            aspect = img.width / img.height
            if aspect > (W / H) * 1.35:  # landscape photo in a vertical frame
                m = ["pan_right", "pan_left"][side % 2]
                side += 1
            else:
                prev = out[-1] if out else ""
                m = "pull_out" if prev == "push_in" else "push_in"
                if prev in ("push_in", "pull_out") and len(out) % 3 == 2:
                    m = "push_in_left" if side % 2 else "push_in_right"
                    side += 1
        out.append(m)
    return out


class _ShotPlate:
    """A photo prepared for camera moves inside a W x H frame."""

    SUPER = 1.25  # keep extra resolution so push-ins stay sharp

    def __init__(self, img: Image.Image, motion: str, W: int, H: int):
        self.W, self.H, self.motion = W, H, motion
        cover = max(W / img.width, H / img.height)
        # base = image scaled to just cover the frame; stored at SUPER x for detail
        self.bw, self.bh = img.width * cover, img.height * cover
        s = self.SUPER
        self.img = img.resize(
            (max(1, round(self.bw * s)), max(1, round(self.bh * s))), Image.LANCZOS
        )
        self.start, self.end = self._keyframes()

    def _keyframes(self):
        W, H, bw, bh = self.W, self.H, self.bw, self.bh
        cx, cy = bw / 2, bh / 2
        m = self.motion

        def clamp(z, x, y):
            vw, vh = W / z, H / z
            x = min(max(x, vw / 2), bw - vw / 2)
            y = min(max(y, vh / 2), bh - vh / 2)
            return (z, x, y)

        if m == "push_in":
            return clamp(1.0, cx, cy), clamp(1.16, cx, cy)
        if m == "pull_out":
            return clamp(1.16, cx, cy), clamp(1.0, cx, cy)
        if m in ("pan_left", "pan_right"):
            z = 1.06
            vw = W / z
            room = bw - vw
            travel = min(room, max(vw * 0.45, 0))  # tasteful slide, not whiplash
            a, b = cx - travel / 2, cx + travel / 2
            if m == "pan_left":  # camera moves left => view goes right->left
                a, b = b, a
            return clamp(z, a, cy), clamp(z, b, cy)
        if m in ("tilt_up", "tilt_down"):
            z = 1.1
            vh = H / z
            travel = min(bh - vh, vh * 0.35)
            a, b = cy + travel / 2, cy - travel / 2
            if m == "tilt_down":
                a, b = b, a
            return clamp(z, cx, a), clamp(z, cx, b)
        if m in ("push_in_left", "push_in_right"):
            d = W * 0.06 * (-1 if m == "push_in_left" else 1)
            return clamp(1.02, cx - d, cy), clamp(1.18, cx + d, cy)
        return clamp(1.0, cx, cy), clamp(1.0, cx, cy)

    def frame(self, t: float) -> Image.Image:
        e = _ease(t)
        z0, x0, y0 = self.start
        z1, x1, y1 = self.end
        # interpolate zoom geometrically so speed feels constant
        z = z0 * (z1 / z0) ** e
        x = x0 + (x1 - x0) * e
        y = y0 + (y1 - y0) * e
        s = self.SUPER
        k = s / z
        data = (k, 0, s * x - k * self.W / 2, 0, k, s * y - k * self.H / 2)
        return self.img.transform((self.W, self.H), Image.AFFINE, data, RESAMPLE)


class _FitPlate:
    """Whole photo visible (never cropped) over a blurred, darkened copy of itself."""

    def __init__(self, img: Image.Image, motion: str, W: int, H: int):
        self.W, self.H = W, H
        fit = min(W / img.width, H / img.height)
        self.fw, self.fh = img.width * fit, img.height * fit
        self.img = img.resize((max(1, round(self.fw)), max(1, round(self.fh))), Image.LANCZOS)
        cover = max(W / img.width, H / img.height) * 1.08
        small = img.resize((max(2, round(img.width * cover / 8)), max(2, round(img.height * cover / 8))), Image.BILINEAR)
        small = small.filter(ImageFilter.GaussianBlur(6))
        bg = small.resize((round(small.width * 8), round(small.height * 8)), Image.BICUBIC)
        bx, by = (bg.width - W) // 2, (bg.height - H) // 2
        bg = bg.crop((bx, by, bx + W, by + H))
        self.bg = Image.blend(bg, Image.new("RGB", (W, H)), 0.38)
        rx = lambda sc: max(0.0, (W - self.fw * sc) / 2)
        ry = lambda sc: min(max(0.0, (H - self.fh * sc) / 2), H * 0.05)
        table = {
            "push_in": ((0.9, 0, 0), (1, 0, 0)),
            "pull_out": ((1, 0, 0), (0.9, 0, 0)),
            "pan_left": ((0.92, -rx(0.92), 0), (0.94, rx(0.94), 0)),
            "pan_right": ((0.92, rx(0.92), 0), (0.94, -rx(0.94), 0)),
            "tilt_up": ((0.94, 0, -ry(0.94)), (0.96, 0, ry(0.96))),
            "tilt_down": ((0.94, 0, ry(0.94)), (0.96, 0, -ry(0.96))),
            "push_in_left": ((0.9, rx(0.9), 0), (1, 0, 0)),
            "push_in_right": ((0.9, -rx(0.9), 0), (1, 0, 0)),
        }
        self.a, self.b = table.get(motion, ((1, 0, 0), (1, 0, 0)))

    def frame(self, t: float) -> Image.Image:
        e = _ease(t)
        W, H = self.W, self.H
        (s0, x0, y0), (s1, x1, y1) = self.a, self.b
        sc = s0 + (s1 - s0) * e
        bs = 1 + 0.04 * e
        k = 1 / bs
        out = self.bg.transform((W, H), Image.AFFINE, (k, 0, W / 2 - k * W / 2, 0, k, H / 2 - k * H / 2), RESAMPLE)
        w, h = self.fw * sc, self.fh * sc
        dx, dy = x0 + (x1 - x0) * e, y0 + (y1 - y0) * e
        # place the photo with sub-pixel precision via an affine transform of a padded layer
        ox, oy = (W - w) / 2 + dx, (H - h) / 2 + dy
        kk = self.img.width / w
        x0i, y0i = max(0, int(ox)), max(0, int(oy))
        x1i, y1i = min(W, int(math.ceil(ox + w))), min(H, int(math.ceil(oy + h)))
        bw, bh = x1i - x0i, y1i - y0i
        if bw > 0 and bh > 0:
            patch = self.img.transform((bw, bh), Image.AFFINE, (kk, 0, (x0i - ox) * kk, 0, kk, (y0i - oy) * kk), RESAMPLE)
            out.paste(patch, (x0i, y0i))
        return out


def _shadowed_text_layer(W: int, H: int, draw_fn) -> Image.Image:
    layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(shadow), (0, 0, 0, 170))
    shadow = shadow.filter(ImageFilter.GaussianBlur(max(2, W // 180)))
    draw_fn(ImageDraw.Draw(layer), (255, 255, 255, 255))
    return Image.alpha_composite(shadow, layer)


def _wrap(text: str, font, max_w: int) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        cur = ""
        for word in para.split():
            trial = f"{cur} {word}".strip()
            if font.getlength(trial) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        lines.append(cur)
    return [l for l in lines if l is not None]


def _gradient(W: int, H: int, top: bool, strength: int = 190, frac: float = 0.42) -> Image.Image:
    h = int(H * frac)
    col = Image.linear_gradient("L").resize((1, h))  # 0 at top -> 255 bottom
    if top:
        col = ImageOps.flip(col)
    col = col.point(lambda v: int(strength * (v / 255) ** 1.6))
    alpha = Image.new("L", (W, H), 0)
    alpha.paste(col.resize((W, h)), (0, 0 if top else H - h))
    g = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    g.putalpha(alpha)
    return g


def _lower_third(W: int, H: int, big: str, small: str) -> Image.Image:
    u = W / 1080
    fb, fs = _font("bold", int(72 * u)), _font("regular", int(40 * u))
    margin = int(72 * u)
    big_lines = _wrap(big, fb, W - 2 * margin) if big else []
    small_lines = _wrap(small, fs, W - 2 * margin) if small else []
    lh_b, lh_s = int(84 * u), int(52 * u)
    total = len(big_lines) * lh_b + (int(16 * u) if big_lines and small_lines else 0) + len(small_lines) * lh_s
    y0 = H - int(260 * u) - total

    def draw(d: ImageDraw.ImageDraw, fill):
        y = y0
        for l in big_lines:
            d.text((margin, y), l, font=fb, fill=fill)
            y += lh_b
        if big_lines and small_lines:
            y += int(16 * u)
        for l in small_lines:
            d.text((margin, y), l, font=fs, fill=fill)
            y += lh_s

    return Image.alpha_composite(_gradient(W, H, top=False), _shadowed_text_layer(W, H, draw))


def _caption(W: int, H: int, text: str) -> Image.Image:
    u = W / 1080
    f = _font("bold", int(46 * u))
    margin = int(72 * u)
    y = int(170 * u)

    def draw(d, fill):
        d.text((margin, y), text.upper(), font=f, fill=fill)
        d.rectangle((margin, y - int(26 * u), margin + int(64 * u), y - int(20 * u)), fill=fill)

    return Image.alpha_composite(_gradient(W, H, top=True, strength=120, frac=0.25), _shadowed_text_layer(W, H, draw))


def _outro(W: int, H: int, big: str, small: str) -> Image.Image:
    u = W / 1080
    fb, fs = _font("bold", int(80 * u)), _font("regular", int(44 * u))
    margin = int(90 * u)
    bl = _wrap(big, fb, W - 2 * margin) if big else []
    sl = _wrap(small, fs, W - 2 * margin) if small else []
    lh_b, lh_s, gap = int(94 * u), int(60 * u), int(36 * u)
    total = len(bl) * lh_b + len(sl) * lh_s + (gap if bl and sl else 0)
    y0 = (H - total) // 2

    def draw(d, fill):
        y = y0
        for l in bl:
            d.text(((W - fb.getlength(l)) / 2, y), l, font=fb, fill=fill)
            y += lh_b
        if bl and sl:
            line_w = int(90 * u)
            d.rectangle(((W - line_w) / 2, y + gap / 2 - 2 * u, (W + line_w) / 2, y + gap / 2 + 2 * u), fill=fill)
            y += gap
        for l in sl:
            d.text(((W - fs.getlength(l)) / 2, y), l, font=fs, fill=fill)
            y += lh_s

    dim = Image.new("RGBA", (W, H), (0, 0, 0, 150))
    return Image.alpha_composite(dim, _shadowed_text_layer(W, H, draw))


def _fade(t: float, start: float, end: float, fin: float = 0.5, fout: float = 0.5) -> float:
    if t < start or t > end:
        return 0.0
    a = min(1.0, (t - start) / fin) if fin > 0 else 1.0
    b = min(1.0, (end - t) / fout) if fout > 0 else 1.0
    return max(0.0, min(a, b))


class _Overlay:
    """RGBA overlay cropped to its content so per-frame compositing is cheap."""

    def __init__(self, img: Image.Image, start: float, end: float, fin=0.5, fout=0.5):
        bbox = img.getchannel("A").getbbox() or (0, 0, 1, 1)
        self.box = bbox
        self.img = img.crop(bbox)
        self.alpha = self.img.getchannel("A")
        self.start, self.end, self.fin, self.fout = start, end, fin, fout

    def apply(self, frame: Image.Image, t: float) -> None:
        a = _fade(t, self.start, self.end, self.fin, self.fout)
        if a <= 0:
            return
        mask = self.alpha if a >= 1 else self.alpha.point(lambda v: int(v * a))
        frame.paste(self.img.convert("RGB"), self.box[:2], mask)


def load_photo(path: str) -> Image.Image:
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)
    return img.convert("RGB")


def render(spec: RenderSpec, progress: Callable[[float], None] | None = None) -> str:
    if not spec.shots:
        raise ValueError("at least one photo is required")
    W, H = QUALITY.get(spec.quality, QUALITY["fullhd"])
    fps = spec.fps
    n = len(spec.shots)
    T = max(0.0, min(spec.transition, 1.5)) if n > 1 else 0.0
    total = max(3.0, min(float(spec.duration), 120.0))

    # shot lengths: weights share (total + overlaps)
    weights = [max(0.2, s.weight) for s in spec.shots]
    span = total + (n - 1) * T
    lengths = [span * w / sum(weights) for w in weights]
    if min(lengths) < T * 2 + 0.3:
        T = max(0.0, min(lengths) / 2 - 0.15)
        span = total + (n - 1) * T
        lengths = [span * w / sum(weights) for w in weights]
    starts, acc = [], 0.0
    for L in lengths:
        starts.append(acc)
        acc += L - T

    images = [load_photo(s.path) for s in spec.shots]
    if spec.framing == "fill":
        motions = _resolve_auto([s.motion for s in spec.shots], images, W, H)
        plates = [_ShotPlate(img, m, W, H) for img, m in zip(images, motions)]
    else:
        cycle = ["push_in", "pan_right", "pull_out", "push_in_left", "pan_left", "push_in_right"]
        motions = [s.motion if s.motion in MOTIONS and s.motion != "auto" else cycle[i % 6] for i, s in enumerate(spec.shots)]
        plates = [_FitPlate(img, m, W, H) for img, m in zip(images, motions)]
    del images

    overlays: list[_Overlay] = []
    for i, s in enumerate(spec.shots):
        if s.caption.strip():
            a = starts[i] + (T if i else 0) + 0.2
            b = starts[i] + lengths[i] - T - 0.1
            if b - a > 0.8:
                overlays.append(_Overlay(_caption(W, H, s.caption.strip()), a, b, 0.4, 0.4))
    outro_len = 0.0
    if spec.outro_title or spec.outro_subtitle:
        outro_len = min(3.0, total * 0.25)
        overlays.append(_Overlay(_outro(W, H, spec.outro_title, spec.outro_subtitle), total - outro_len, total + 1, 0.6, 0))
    if spec.title or spec.subtitle:
        end = min(lengths[0] + (lengths[1] if n > 1 else 0) - T, total - outro_len) if n > 1 else total - outro_len
        end = max(end, min(3.5, total - outro_len))
        overlays.append(_Overlay(_lower_third(W, H, spec.title, spec.subtitle), 0.3, end, 0.6, 0.5))

    nframes = int(round(total * fps))
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(fps), "-i", "-",
    ]
    if spec.music_path:
        cmd += ["-stream_loop", "-1", "-i", spec.music_path]
    cmd += [
        "-c:v", "libx264", "-preset", os.environ.get("X264_PRESET", "veryfast"), "-crf", "20",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-r", str(fps),
    ]
    if spec.music_path:
        fade_st = max(0.0, total - 2.0)
        vol = max(0.0, min(spec.music_volume, 1.5))
        cmd += [
            "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "160k",
            "-af", f"volume={vol},afade=t=in:d=0.4,afade=t=out:st={fade_st:.2f}:d=2",
            "-t", f"{total:.3f}",
        ]
    cmd.append(spec.out_path)

    def make_frame(f: int) -> bytes:
        t = f / fps
        active = [i for i in range(n) if starts[i] <= t < starts[i] + lengths[i]] or [n - 1]
        i = active[0]
        frame = plates[i].frame((t - starts[i]) / lengths[i])
        if len(active) > 1:
            j = active[1]
            nxt = plates[j].frame((t - starts[j]) / lengths[j])
            mix = _ease((t - starts[j]) / T) if T > 0 else 1.0
            frame = Image.blend(frame, nxt, mix)
        for ov in overlays:
            ov.apply(frame, t)
        # fade in from black; fade out to black unless an outro card closes the video
        edge = min(t / 0.35, 1.0)
        if not has_outro:
            edge = min(edge, (total - t) / 0.35)
        if edge < 1.0:
            frame = Image.blend(Image.new("RGB", (W, H)), frame, max(0.0, edge))
        return frame.tobytes()

    has_outro = bool(spec.outro_title or spec.outro_subtitle)
    workers = int(os.environ.get("RENDER_THREADS", 0)) or min(4, os.cpu_count() or 1)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        with ThreadPoolExecutor(workers) as pool:
            batch = workers * 2
            for b in range(0, nframes, batch):
                for data in pool.map(make_frame, range(b, min(b + batch, nframes))):
                    proc.stdin.write(data)
                if progress:
                    progress(b / nframes)
        proc.stdin.close()
    except BrokenPipeError:
        pass
    err = proc.stderr.read().decode(errors="replace")
    if proc.wait() != 0:
        raise RuntimeError(f"ffmpeg failed: {err.strip()[-800:]}")
    if progress:
        progress(1.0)
    return spec.out_path
