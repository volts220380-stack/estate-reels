"""Sessions (uploaded photos + music) and render jobs, kept on local disk."""

from __future__ import annotations

import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageOps

from .renderer import RenderSpec, Shot, render

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data")).resolve()
SESSIONS = DATA_DIR / "sessions"
JOBS = DATA_DIR / "jobs"
MAX_PHOTOS = int(os.environ.get("MAX_PHOTOS", 20))
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", 25))
TTL_HOURS = float(os.environ.get("TTL_HOURS", 48))

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
MUSIC_EXT = {".mp3", ".m4a", ".aac", ".wav", ".ogg"}

try:  # iPhone photos
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # pragma: no cover
    pass

for d in (SESSIONS, JOBS):
    d.mkdir(parents=True, exist_ok=True)

_ID = re.compile(r"^[A-Za-z0-9_-]{6,40}$")


def public_base_url() -> str:
    url = os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if not url and os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
        url = "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
    if not url and os.environ.get("FLY_APP_NAME"):
        url = f"https://{os.environ['FLY_APP_NAME']}.fly.dev"
    return (url or f"http://localhost:{os.environ.get('PORT', 8000)}").rstrip("/")


def _check_id(x: str) -> str:
    if not _ID.match(x or ""):
        raise KeyError("bad id")
    return x


# ---------------------------------------------------------------- sessions

def new_session() -> str:
    sid = secrets.token_urlsafe(9)
    (SESSIONS / sid / "photos").mkdir(parents=True)
    (SESSIONS / sid / "thumbs").mkdir()
    return sid


def session_dir(sid: str) -> Path:
    p = SESSIONS / _check_id(sid)
    if not p.is_dir():
        raise KeyError("session not found")
    return p


def _order_file(sid: str) -> Path:
    return session_dir(sid) / "order.json"


def list_photos(sid: str) -> list[str]:
    d = session_dir(sid)
    names = sorted(p.name for p in (d / "photos").iterdir() if p.suffix == ".jpg")
    f = _order_file(sid)
    if f.exists():
        order = [n for n in json.loads(f.read_text()) if n in names]
        names = order + [n for n in names if n not in order]
    return names


def set_order(sid: str, names: list[str]) -> None:
    _order_file(sid).write_text(json.dumps(names))


def add_photo(sid: str, data: bytes, filename: str = "") -> str:
    d = session_dir(sid)
    existing = list_photos(sid)
    if len(existing) >= MAX_PHOTOS:
        raise ValueError(f"максимум {MAX_PHOTOS} фото")
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValueError(f"файл больше {MAX_UPLOAD_MB} МБ")
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    except Exception as e:
        raise ValueError(f"не удалось прочитать изображение {filename!r}") from e
    if max(img.size) > 4096:  # plenty for 1080p moves
        img.thumbnail((4096, 4096), Image.LANCZOS)
    idx = 1 + max([int(n.split(".")[0]) for n in existing] or [0])
    name = f"{idx:02d}.jpg"
    img.save(d / "photos" / name, quality=92)
    th = img.copy()
    th.thumbnail((480, 480), Image.LANCZOS)
    th.save(d / "thumbs" / name, quality=80)
    meta = _meta(sid)
    meta.setdefault("names", {})[name] = filename[:120]
    _save_meta(sid, meta)
    set_order(sid, existing + [name])
    return name


def delete_photo(sid: str, name: str) -> None:
    d = session_dir(sid)
    if not re.fullmatch(r"\d{2,3}\.jpg", name):
        raise KeyError("bad name")
    for sub in ("photos", "thumbs"):
        (d / sub / name).unlink(missing_ok=True)
    set_order(sid, [n for n in list_photos(sid) if n != name])


def _meta(sid: str) -> dict:
    f = session_dir(sid) / "meta.json"
    return json.loads(f.read_text()) if f.exists() else {}


def _save_meta(sid: str, meta: dict) -> None:
    (session_dir(sid) / "meta.json").write_text(json.dumps(meta, ensure_ascii=False))


def original_names(sid: str) -> dict:
    return _meta(sid).get("names", {})


def set_music(sid: str, data: bytes, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in MUSIC_EXT:
        raise ValueError("поддерживаются mp3, m4a, aac, wav, ogg")
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise ValueError(f"файл больше {MAX_UPLOAD_MB} МБ")
    d = session_dir(sid)
    clear_music(sid)
    (d / f"music{ext}").write_bytes(data)
    meta = _meta(sid)
    meta["music_name"] = filename[:120]
    _save_meta(sid, meta)
    return filename


def clear_music(sid: str) -> None:
    for p in session_dir(sid).glob("music.*"):
        p.unlink()


def music_path(sid: str) -> str | None:
    found = list(session_dir(sid).glob("music.*"))
    return str(found[0]) if found else None


def session_info(sid: str) -> dict:
    base = public_base_url()
    return {
        "session_id": sid,
        "photos": [
            {"name": n, "original": original_names(sid).get(n, ""), "thumb": f"{base}/files/{sid}/thumbs/{n}"}
            for n in list_photos(sid)
        ],
        "music": _meta(sid).get("music_name") if music_path(sid) else None,
        "upload_url": f"{base}/?session={sid}",
    }


# ------------------------------------------------------- download by URL

def _safe_host(url: str) -> None:
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("нужна ссылка http(s)")
    for info in socket.getaddrinfo(u.hostname, None):
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise ValueError("ссылка ведёт во внутреннюю сеть")


def fetch_url(url: str, limit_mb: int = MAX_UPLOAD_MB) -> bytes:
    _safe_host(url)
    req = urllib.request.Request(url, headers={"User-Agent": "estate-reels/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(limit_mb * 1024 * 1024 + 1)
    if len(data) > limit_mb * 1024 * 1024:
        raise ValueError(f"файл больше {limit_mb} МБ")
    return data


# ------------------------------------------------------------------ jobs

_jobs: dict[str, dict] = {}
_lock = threading.Lock()
_pool = ThreadPoolExecutor(int(os.environ.get("RENDER_WORKERS", 1)))


def _public_job(job: dict) -> dict:
    out = {k: job[k] for k in ("job_id", "status", "progress", "error", "created", "duration") if k in job}
    base = public_base_url()
    out["page_url"] = f"{base}/watch/{job['job_id']}"
    if job["status"] == "done":
        out["video_url"] = f"{base}/v/{job['job_id']}.mp4"
    with _lock:
        ahead = [j for j in _jobs.values() if j["status"] == "queued" and j["created"] < job["created"]]
    if job["status"] == "queued":
        out["queue_position"] = len(ahead) + 1
    return out


def submit(sid: str, shots: list[dict], options: dict) -> dict:
    """shots: [{photo, motion?, caption?, weight?}]; empty -> all photos in order."""
    d = session_dir(sid)
    names = list_photos(sid)
    if not names:
        raise ValueError("в сессии нет фото")
    if not shots:
        shots = [{"photo": n} for n in names]
    resolved: list[Shot] = []
    for s in shots[:MAX_PHOTOS * 2]:
        ref = str(s.get("photo", "")).strip()
        if ref.isdigit():
            idx = int(ref) - 1
            if not 0 <= idx < len(names):
                raise ValueError(f"нет фото с номером {ref}")
            ref = names[idx]
        if ref not in names:
            raise ValueError(f"фото {ref!r} не найдено в сессии")
        resolved.append(
            Shot(
                path=str(d / "photos" / ref),
                motion=str(s.get("motion") or "auto"),
                caption=str(s.get("caption") or "")[:60],
                weight=float(s.get("weight") or 1.0),
            )
        )
    jid = secrets.token_urlsafe(9)
    (JOBS / jid).mkdir()
    music = music_path(sid) if options.get("use_music", True) else None
    spec = RenderSpec(
        shots=resolved,
        out_path=str(JOBS / jid / "video.mp4"),
        duration=float(options.get("duration") or 14),
        transition=float(options.get("transition", 0.6)),
        quality=options.get("quality") or "fullhd",
        title=str(options.get("title") or "")[:120],
        subtitle=str(options.get("subtitle") or "")[:160],
        outro_title=str(options.get("outro_title") or "")[:80],
        outro_subtitle=str(options.get("outro_subtitle") or "")[:200],
        music_path=music,
        music_volume=float(options.get("music_volume", 0.8)),
        framing="fill" if options.get("framing") == "fill" else "fit",
    )
    job = {"job_id": jid, "status": "queued", "progress": 0.0, "created": time.time(), "duration": spec.duration}
    with _lock:
        _jobs[jid] = job
    (JOBS / jid / "job.json").write_text(json.dumps(job))

    def run():
        job["status"] = "rendering"
        try:
            render(spec, progress=lambda p: job.__setitem__("progress", round(p, 3)))
            job.update(status="done", progress=1.0)
        except Exception as e:  # surfaced to the user
            job.update(status="error", error=str(e)[:500])
        (JOBS / jid / "job.json").write_text(json.dumps(job))

    _pool.submit(run)
    return _public_job(job)


def get_job(jid: str) -> dict:
    _check_id(jid)
    with _lock:
        job = _jobs.get(jid)
    if job is None:
        f = JOBS / jid / "job.json"
        if not f.exists():
            raise KeyError("job not found")
        job = json.loads(f.read_text())
        if job["status"] in ("queued", "rendering"):  # server restarted mid-render
            job.update(status="error", error="рендер прерван перезапуском сервера, запустите ещё раз")
    return _public_job(job)


def video_path(jid: str) -> Path:
    p = JOBS / _check_id(jid) / "video.mp4"
    if not p.exists():
        raise KeyError("video not found")
    return p


def cleanup_loop() -> None:
    while True:
        cutoff = time.time() - TTL_HOURS * 3600
        for root in (SESSIONS, JOBS):
            for p in root.iterdir():
                try:
                    if p.stat().st_mtime < cutoff:
                        shutil.rmtree(p, ignore_errors=True)
                        _jobs.pop(p.name, None)
                except FileNotFoundError:
                    pass
        time.sleep(3600)
