"""Web studio + MCP server (Streamable HTTP at /mcp) for property reels."""

from __future__ import annotations

import contextlib
import os
import threading
import time
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from mcp.server.fastmcp import FastMCP, Image as McpImage
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

from . import storage
from .renderer import MOTIONS

STATIC = Path(__file__).parent / "static"
BRAND = os.environ.get("BRAND_NAME", "EstateReels")

# ====================================================================== MCP

mcp = FastMCP(
    BRAND,
    instructions=(
        "Turns property photos into a cinematic vertical (9:16) real-estate video with smooth camera "
        "moves, crossfades, titles and music.\n"
        "Workflow:\n"
        "1. Photos attached in the chat cannot be passed to this server directly. Call create_upload_link "
        "and give the user the link to upload photos (and optionally music). If the user has public image "
        "URLs, use add_photos_from_urls instead.\n"
        "2. Call get_photos to SEE the uploaded photos, then choose the order of shots the user asked for "
        "(e.g. interior first, facade third, best exterior last), a motion and an optional short caption per shot.\n"
        "3. Call render_video. It waits up to ~50 s; if the video is not ready yet, poll get_video_status.\n"
        "4. Give the user the video_url (direct mp4) and page_url (watch/download page).\n"
        "Reply to the user in their language."
    ),
    stateless_http=True,
    json_response=True,
    streamable_http_path="/mcp",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


class ShotIn(BaseModel):
    photo: str = Field(description="Photo name from get_photos (e.g. '03.jpg') or its 1-based number ('3').")
    motion: str = Field("auto", description="Camera move: " + "; ".join(f"{k} = {v}" for k, v in MOTIONS.items()))
    caption: str = Field("", description="Optional short on-screen label, e.g. 'Kitchen'. Max 60 chars.")
    weight: float = Field(1.0, description="Relative screen time; 1.5 = 50% longer than other shots.")


@mcp.tool()
def create_upload_link() -> dict:
    """Create a new upload session. Returns session_id and an upload_url the USER must open to upload
    property photos (up to 20, JPG/PNG/HEIC) and optional background music. Ask the user to tell you
    when the upload is finished, then call get_photos."""
    sid = storage.new_session()
    info = storage.session_info(sid)
    return {
        "session_id": sid,
        "upload_url": info["upload_url"],
        "message_for_user": "Откройте ссылку, загрузите фото (и музыку, если нужна), затем напишите мне «готово».",
    }


@mcp.tool()
def add_photos_from_urls(
    urls: Annotated[list[str], Field(description="Public http(s) image URLs, in the desired order.")],
    session_id: Annotated[str, Field(description="Existing session to add to; omit to create a new one.")] = "",
) -> dict:
    """Download photos from public URLs into a session (creates one if session_id is empty)."""
    sid = session_id or storage.new_session()
    added, errors = [], []
    for u in urls[: storage.MAX_PHOTOS]:
        try:
            added.append(storage.add_photo(sid, storage.fetch_url(u), u.rsplit("/", 1)[-1]))
        except Exception as e:
            errors.append({"url": u, "error": str(e)})
    return {"session_id": sid, "added": added, "errors": errors, "upload_url": storage.session_info(sid)["upload_url"]}


@mcp.tool()
def get_photos(session_id: str) -> list:
    """List the photos in a session WITH small previews, so you can see which are interiors,
    facades, kitchens etc. and plan the shot order. Also says whether music was uploaded."""
    try:
        info = storage.session_info(session_id)
    except KeyError:
        return ["Session not found or expired. Call create_upload_link again."]
    if not info["photos"]:
        return [f"No photos uploaded yet. Ask the user to upload them at {info['upload_url']}"]
    out: list = [
        f"{len(info['photos'])} photos; music: {info['music'] or 'none'}. "
        "Each preview below is preceded by its name."
    ]
    d = storage.session_dir(session_id)
    for i, p in enumerate(info["photos"], 1):
        out.append(f"#{i} {p['name']} (original file: {p['original'] or '-'})")
        out.append(McpImage(data=(d / "thumbs" / p["name"]).read_bytes(), format="jpeg"))
    return out


@mcp.tool()
async def render_video(
    session_id: str,
    shots: Annotated[
        list[ShotIn],
        Field(description="Shots in playback order. Omit to use every photo in upload order with automatic moves."),
    ] = [],
    duration_seconds: Annotated[float, Field(ge=3, le=120, description="Total video length.")] = 14,
    title: Annotated[str, Field(description="Big opening title, e.g. the address or 'Modern family home'.")] = "",
    subtitle: Annotated[str, Field(description="Smaller opening line, e.g. '4 bd · 3 ba · $1,250,000'.")] = "",
    outro_title: Annotated[str, Field(description="Closing card headline, e.g. agent name or 'Book a viewing'.")] = "",
    outro_subtitle: Annotated[str, Field(description="Closing card details, e.g. phone / website. Use \\n for new lines.")] = "",
    use_music: Annotated[bool, Field(description="Use music uploaded to the session, if any.")] = True,
    transition_seconds: Annotated[float, Field(ge=0, le=1.5, description="Crossfade length.")] = 0.6,
    quality: Annotated[str, Field(description="'fullhd' (1080x1920) or 'hd' (720x1280, faster).")] = "fullhd",
    framing: Annotated[str, Field(description="'fit' = whole photo visible over a blurred backdrop (default, nothing cropped); 'fill' = photo fills the screen, edges cropped.")] = "fit",
) -> dict:
    """Render the vertical 9:16 video. Waits up to ~50 s for the result; if status is still
    'queued' or 'rendering', call get_video_status(job_id) a bit later."""
    import asyncio

    try:
        job = storage.submit(
            session_id,
            [s.model_dump() if isinstance(s, BaseModel) else dict(s) for s in shots],
            dict(
                duration=duration_seconds, title=title, subtitle=subtitle, outro_title=outro_title,
                outro_subtitle=outro_subtitle, use_music=use_music, transition=transition_seconds, quality=quality, framing=framing,
            ),
        )
    except (KeyError, ValueError) as e:
        return {"status": "error", "error": str(e)}
    deadline = time.time() + 50
    while time.time() < deadline and job["status"] in ("queued", "rendering"):
        await asyncio.sleep(2)
        job = storage.get_job(job["job_id"])
    return job


@mcp.tool()
def get_video_status(job_id: str) -> dict:
    """Check a render job. When status is 'done', video_url is the mp4 and page_url a watch/download page."""
    try:
        return storage.get_job(job_id)
    except KeyError:
        return {"status": "error", "error": "job not found or expired"}


# ===================================================================== Web

mcp_app = mcp.streamable_http_app()


@contextlib.asynccontextmanager
async def lifespan(_app):
    threading.Thread(target=storage.cleanup_loop, daemon=True).start()
    async with mcp.session_manager.run():
        yield


app = FastAPI(title=BRAND, lifespan=lifespan, docs_url=None, redoc_url=None)


def _nf(fn, *a):
    try:
        return fn(*a)
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text().replace("{{BRAND}}", BRAND)


@app.get("/watch/{jid}", response_class=HTMLResponse)
def watch(jid: str):
    _nf(storage.get_job, jid)
    return (STATIC / "watch.html").read_text().replace("{{BRAND}}", BRAND)


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/api/sessions")
def api_new_session():
    return storage.session_info(storage.new_session())


@app.get("/api/sessions/{sid}")
def api_session(sid: str):
    return _nf(storage.session_info, sid)


@app.post("/api/sessions/{sid}/photos")
async def api_upload(sid: str, files: list[UploadFile] = File(...)):
    _nf(storage.session_dir, sid)
    errors = []
    for f in files:
        try:
            storage.add_photo(sid, await f.read(), f.filename or "")
        except ValueError as e:
            errors.append(f"{f.filename}: {e}")
    info = storage.session_info(sid)
    info["errors"] = errors
    return info


@app.delete("/api/sessions/{sid}/photos/{name}")
def api_delete(sid: str, name: str):
    _nf(storage.delete_photo, sid, name)
    return storage.session_info(sid)


class OrderIn(BaseModel):
    order: list[str]


@app.put("/api/sessions/{sid}/order")
def api_order(sid: str, body: OrderIn):
    _nf(storage.session_dir, sid)
    storage.set_order(sid, body.order)
    return storage.session_info(sid)


@app.post("/api/sessions/{sid}/music")
async def api_music(sid: str, file: UploadFile = File(...)):
    _nf(storage.set_music, sid, await file.read(), file.filename or "music.mp3")
    return storage.session_info(sid)


@app.delete("/api/sessions/{sid}/music")
def api_music_delete(sid: str):
    _nf(storage.clear_music, sid)
    return storage.session_info(sid)


class RenderIn(BaseModel):
    shots: list[ShotIn] = []
    duration: float = Field(14, ge=3, le=120)
    title: str = ""
    subtitle: str = ""
    outro_title: str = ""
    outro_subtitle: str = ""
    use_music: bool = True
    transition: float = Field(0.6, ge=0, le=1.5)
    quality: str = "fullhd"
    framing: str = "fit"


@app.post("/api/sessions/{sid}/render")
def api_render(sid: str, body: RenderIn):
    opts = body.model_dump(exclude={"shots"})
    return _nf(storage.submit, sid, [s.model_dump() for s in body.shots], opts)


@app.get("/api/jobs/{jid}")
def api_job(jid: str):
    return _nf(storage.get_job, jid)


@app.get("/v/{jid}.mp4")
def video(jid: str, download: int = 0):
    p = _nf(storage.video_path, jid)
    kw = {"filename": f"{BRAND.lower()}-{jid[:6]}.mp4"} if download else {}
    return FileResponse(p, media_type="video/mp4", **kw)


@app.get("/files/{sid}/thumbs/{name}")
def thumb(sid: str, name: str):
    d = _nf(storage.session_dir, sid)
    p = d / "thumbs" / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="image/jpeg")


@app.get("/motions")
def motions():
    return MOTIONS


# MCP lives at /mcp; mounted last so the routes above take precedence
app.mount("/", mcp_app)
