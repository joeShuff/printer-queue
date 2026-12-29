"""
FlashForge AD5X Printer Queue - Transparent Proxy Mode
=======================================================

Sits between OrcaSlicer and your AD5X. Proxies all status/control endpoints
live to the printer. Intercepts /uploadGcode, saves the raw request body to
disk and stores metadata in SQLite. /queue/next replays the saved request
byte-for-byte to the printer.

OrcaSlicer setup (FlashForge, not OctoPrint):
  IP:           <this server's IP>
  Port:         8898
  Serial:       same as PRINTER_SERIAL env var
  Check Code:   your own code from the UI's Connect dialog (the printer's
                PRINTER_CHECK_CODE also works, and uploads as the admin)

Endpoints
---------
PROXIED:
  POST /product      printer capabilities
  POST /detail       live status + IFS slot info → populates OrcaSlicer picker
  POST /control      pause/resume/cancel etc.
  POST /gcodeList    file list on printer
  POST /gcodeThumb   thumbnail from printer

INTERCEPTED:
  POST /uploadGcode  save raw body + headers, queue the job

QUEUE (Home Assistant / UI) — need a login cookie or an API token:
  GET  /queue                     list your jobs (admins see everyone's)
  GET  /queue/status              live printer state + next queued job
  POST /queue/next                send next queued job to printer (admin)
  DELETE /queue/{id}              soft-delete a job
  POST /queue/cleanup             delete orphaned files + purge deleted DB rows (admin)

BACKUP:
  POST /admin/exports             start a background export: zip of queue.db + uploads/ (admin)
  GET  /admin/exports             list exports; download ready ones for 7 days (admin)
  POST /admin/import              restore that zip, replacing everything (admin, or before setup)

USERS:
  Each user has their own queue and their own slicer check code. The printer's
  real check code still works and uploads as the admin. See app/accounts.py.

UTILITY:
  GET  /health                    no-auth health check
"""

import asyncio
import base64
import json
import logging
import time
from pathlib import Path
from typing import Any

import aiohttp
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Request / response models (used by OpenAPI docs)
# ---------------------------------------------------------------------------

class ControlRequest(BaseModel):
    cmd: str = Field(..., example="jobCtl_cmd",
                     description="Control command name")
    args: dict = Field(default={}, example={"action": "pause"},
                       description="Command arguments")

class ReorderRequest(BaseModel):
    order: list[int] = Field(..., example=[3, 1, 2],
                             description="Job IDs in desired queue order (first = next to print)")

class FilamentConfigRequest(BaseModel):
    slot: int
    material_name: str
    color: str

class FilamentActionRequest(BaseModel):
    slot: int
    action: str


class TemperatureControlRequest(BaseModel):
    bed_temp: int | None = None
    nozzle_temp: int | None = None


class PrintAdjustRequest(BaseModel):
    """Omitted values are left as they are. The limits are FlashForge's slicer's."""
    speed: int | None = Field(None, ge=50, le=150, description="Percent")
    z_offset: float | None = Field(None, ge=-5, le=5, description="mm")
    cooling_fan: int | None = Field(None, ge=0, le=100, description="Percent")
    chamber_fan: int | None = Field(None, ge=0, le=100, description="Percent")

# ---------------------------------------------------------------------------
# Tags for grouping endpoints in Swagger UI
# ---------------------------------------------------------------------------

TAGS = [
    {"name": "Queue",   "description": "Manage the print queue"},
    {"name": "Printer", "description": "Live printer status and control"},
    {"name": "Proxy",   "description": "FlashForge protocol endpoints proxied to the real printer — used by OrcaSlicer, not intended for direct use"},
    {"name": "Utility", "description": "Health check and server info"},
    {"name": "Auth",    "description": "Login, first-run setup, your account and API tokens"},
    {"name": "Admin",   "description": "Users and server settings (admin only)"},
]

from .threemf import extract_meta, extract_thumbnail
from . import access, auth, camera, db, notify, printer_link, users_db
from .access import owned_job, present_job, queue_scope, who
from .accounts import router as accounts_router
from .backup import router as backup_router, sweeper as backup_sweeper
from .auth import current_user, require_admin, require_permission
from .filament_colours import AD5X_PALETTE, snap_to_ad5x_palette
from .config import settings
from .printer_errors import describe
from .version import __version__

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("main")

import os as _os

app = FastAPI(
    title="AD5X Print Queue",
    version=__version__,
    description="""
A self-hosted print queue proxy for the FlashForge AD5X with IFS.

OrcaSlicer connects to this server instead of the printer directly.
Status and control requests are forwarded live to the real printer; uploads are intercepted and queued.

Use `/queue/next` or per-job `/queue/{id}/send` to dispatch jobs when ready.

Each user has their own queue. Every endpoint except `/health`, the `/auth/*`
login endpoints and the FlashForge protocol endpoints needs a login: the UI's
session cookie, or an API token from your account sent as
`Authorization: Bearer <token>`.
""",
    openapi_tags=TAGS,
    # When running as a HA addon, the supervisor sets INGRESS_PATH to the
    # path prefix it uses (e.g. /api/hassio_ingress/xxxx). FastAPI's root_path
    # makes all generated URLs and the Swagger UI work correctly behind the proxy.
    root_path=_os.getenv("INGRESS_PATH", ""),
)


app.middleware("http")(auth.require_login)
app.include_router(accounts_router)
app.include_router(backup_router)


@app.on_event("startup")
async def _start_export_sweeper() -> None:
    asyncio.create_task(backup_sweeper())


@app.on_event("startup")
async def _start_notifier() -> None:
    # The add-on runs a second copy of the app for ingress. Only one may send.
    if _os.getenv("INGRESS_MODE") != "true":
        app.state.notifier = asyncio.create_task(notify.watch(camera_snapshot))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _decode_mappings(raw_b64: str) -> list:
    """Decode base64 materialMappings header → list."""
    if not raw_b64:
        return []
    try:
        return json.loads(base64.b64decode(raw_b64).decode())
    except Exception as exc:
        log.warning("Failed to decode materialMappings: %s", exc)
        return []


# ---------------------------------------------------------------------------
# Proxied endpoints
# ---------------------------------------------------------------------------

_AUTH_FAILED = {"code": 1, "message": "Authentication failed"}


def _slicer(body: dict) -> "access.Who | None":
    return access.slicer_identity(body.get("serialNumber", ""), body.get("checkCode", ""))


def _to_printer(body: dict) -> dict:
    """Swap a user's slicer code for the printer's real credentials."""
    return {**body, **printer_link.printer_auth()}


@app.post("/product", tags=["Proxy"], summary="Printer capabilities", include_in_schema=True)
async def product(request: Request) -> JSONResponse:
    body = await request.json()
    if not _slicer(body):
        return JSONResponse(_AUTH_FAILED)
    return JSONResponse(await printer_link.proxy("/product", _to_printer(body)))


@app.post("/detail", tags=["Proxy"], summary="Live printer status and IFS slot info")
async def detail(request: Request) -> JSONResponse:
    body = await request.json()
    slicer = _slicer(body)
    if not slicer:
        return JSONResponse(_AUTH_FAILED)
    result = await printer_link.proxy("/detail", _to_printer(body))
    info = result.get("detail")
    if isinstance(info, dict):
        # OrcaSlicer's device tab shows these; hide what this user may not see.
        if not access.may(slicer, access.SEE_OTHER_PRINTS, info):
            info["printFileName"] = ""
            info["printFileThumbUrl"] = ""
        if not access.may(slicer, access.VIEW_CAMERA, info):
            info["cameraStreamUrl"] = ""
    return JSONResponse(result)


@app.post("/control", tags=["Proxy"], summary="Raw control passthrough")
async def control(request: Request) -> JSONResponse:
    body = await request.json()
    slicer = _slicer(body)
    if not slicer:
        return JSONResponse(_AUTH_FAILED)
    payload = body.get("payload") or {}
    if not await access.may_send_command(slicer, payload.get("cmd", ""), payload.get("args")):
        return JSONResponse({"code": 1, "message": access.FORBIDDEN})
    return JSONResponse(await printer_link.proxy("/control", _to_printer(body)))


@app.post("/gcodeList", tags=["Proxy"], summary="File list on printer (admin code only)")
async def gcode_list(request: Request) -> JSONResponse:
    body = await request.json()
    slicer = _slicer(body)
    if not slicer or not slicer.is_admin:
        return JSONResponse(_AUTH_FAILED)
    return JSONResponse(await printer_link.proxy("/gcodeList", _to_printer(body)))


@app.post("/gcodeThumb", tags=["Proxy"], summary="Thumbnail from printer storage (admin code only)")
async def gcode_thumb(request: Request) -> JSONResponse:
    body = await request.json()
    slicer = _slicer(body)
    if not slicer or not slicer.is_admin:
        return JSONResponse(_AUTH_FAILED)
    return JSONResponse(await printer_link.proxy("/gcodeThumb", _to_printer(body)))


# ---------------------------------------------------------------------------
# Intercepted: /uploadGcode
# ---------------------------------------------------------------------------

@app.post("/uploadGcode", tags=["Proxy"], summary="Intercept OrcaSlicer upload and queue the job")
async def upload_gcode(request: Request) -> JSONResponse:
    """
    Save the raw multipart body to disk and record the job in the queue.
    Nothing is forwarded to the printer yet.
    """
    serial = request.headers.get("serialnumber", "")
    check_code = request.headers.get("checkcode", "")
    uploader = access.slicer_identity(serial, check_code)
    if not uploader:
        return JSONResponse(_AUTH_FAILED)

    # -- Read the raw body as-is --
    raw_body = await request.body()

    # -- Parse multipart just enough to pull UI metadata --
    try:
        form = await request.form()
    except Exception as exc:
        log.error("Failed to parse multipart form: %s", exc)
        return JSONResponse({"code": 1, "message": "Bad multipart body"})

    file_field = form.get("gcodeFile")
    if file_field is None:
        return JSONResponse({"code": 1, "message": "No gcodeFile field"})

    filename = file_field.filename or "unknown.gcode"
    file_bytes = await file_field.read()
    file_size = len(file_bytes)

    # -- Decode UI metadata from headers --
    material_mappings = _decode_mappings(request.headers.get("materialmappings", ""))
    use_matl_station  = request.headers.get("usematlstation", "false").lower() == "true"
    leveling          = request.headers.get("levelingbeforeprint", "false").lower() == "true"
    tool_count        = int(request.headers.get("gcodetoolcnt", 1))
    printing_time     = int(request.headers.get("printingtime", 0))
    total_layers      = int(request.headers.get("totallayers", 0))

    # -- Strip hop-by-hop headers, keep OrcaSlicer metadata ones --
    skip = {"host", "content-length", "transfer-encoding", "connection"}
    raw_headers = {k: v for k, v in request.headers.items() if k.lower() not in skip}

    # -- Save raw body to disk, named by job ID to avoid any collisions --
    Path(settings.UPLOAD_DIR).mkdir(parents=True, exist_ok=True)

    # Checked here, with no await before add_job, so uploads sent at the same
    # moment can't all slip under the limit.
    if access.queue_full(uploader):
        log.info("Upload refused: user %s is at their queue limit of %d", uploader.id, uploader.upload_limit)
        return JSONResponse({"code": 1, "message": access.queue_full_message(uploader)})

    # We need the job ID before we can name the file, so insert the row first
    # with a placeholder path, then update it once we know the ID.
    job = db.add_job(
        raw_headers=raw_headers,
        body_path="",  # filled in below
        content_type=request.headers.get("content-type", ""),
        filename=filename,
        file_size=file_size,
        tool_count=tool_count,
        use_matl_station=use_matl_station,
        leveling_before_print=leveling,
        printing_time=printing_time,
        total_layers=total_layers,
        material_mappings=material_mappings,
        owner_id=uploader.id,
    )

    body_path = Path(settings.UPLOAD_DIR) / f"{job['id']}.body"
    body_path.write_bytes(raw_body)
    db.set_body_path(job["id"], str(body_path))
    job["body_path"] = str(body_path)

    # Preserve compound extensions like .gcode.3mf
    name = Path(filename).name
    suffix = name[name.index("."):]  if "." in name else ""
    gcode_path = Path(settings.UPLOAD_DIR) / f"{job['id']}{suffix}"
    gcode_path.write_bytes(file_bytes)
    db.set_gcode_path(job["id"], str(gcode_path))

    # Extract print time + layer count from the 3mf metadata.
    # OrcaSlicer does not send these as headers for .gcode.3mf uploads so we
    # parse them out of slice_info.config inside the archive.
    meta = extract_meta(gcode_path)
    if meta.printing_time or meta.total_layers:
        db.set_print_meta(job["id"], meta.printing_time, meta.total_layers)
        log.info("Job %d: printing_time=%ds total_layers=%d",
                 job["id"], meta.printing_time, meta.total_layers)

    log.info("Queued job id=%d filename=%s size=%d owner_id=%s",
             job["id"], filename, file_size, uploader.id)

    # -- Auto-dispatch if OrcaSlicer requested printNow and printer is idle --
    # A regular user's printNow only fires if nobody else's job is waiting.
    print_now = request.headers.get("printnow", "false").lower() == "true"
    if print_now and not uploader.may(access.JUMP_QUEUE) and not access.is_next_in_line(job["id"]):
        print_now = False
        log.info("Job %d: printNow ignored — other jobs are ahead in the queue", job["id"])
    if print_now:
        if await _printer_is_idle():
            log.info("Job %d: printNow=true and printer idle — dispatching immediately", job["id"])
            asyncio.create_task(_dispatch_job(job))
        else:
            log.info("Job %d: printNow=true but printer is busy — job queued", job["id"])

    return JSONResponse({"code": 0, "message": "Success"})


# ---------------------------------------------------------------------------
# Dispatch helpers
# ---------------------------------------------------------------------------

async def _printer_is_idle() -> bool:
    """Return True if the printer is connected and not currently printing."""
    if not settings.PRINTER_IP:
        return False
    try:
        result = await printer_link.proxy("/detail", {
            "serialNumber": settings.PRINTER_SERIAL,
            "checkCode":    settings.PRINTER_CHECK_CODE,
        })
        state = result.get("detail", {}).get("status", "").lower()
        return state in ("ready", "idle", "free")
    except Exception:
        return False


async def _dispatch_job(job: dict) -> None:
    """
    Upload a queued job's saved raw body to the real printer.
    Updates job status to 'sending' → 'sent' or 'error'.
    Safe to call from a background task.
    """
    job_id = job["id"]
    db.set_status(job_id, "sending")

    body_path = Path(job["body_path"])
    if not body_path.exists():
        msg = f"Raw body file missing from disk: {body_path}"
        log.error("Job %d: %s", job_id, msg)
        db.set_status(job_id, "error", msg)
        return

    try:
        raw_body = body_path.read_bytes()
        headers = dict(job["raw_headers"])
        headers["serialnumber"] = settings.PRINTER_SERIAL
        headers["checkcode"]    = settings.PRINTER_CHECK_CODE
        headers["printnow"]     = "true"

        url     = f"{printer_link.PRINTER_BASE}/uploadGcode"
        timeout = aiohttp.ClientTimeout(total=120)

        log.info("Dispatching job %d to printer: %s (%d bytes)",
                 job_id, job["filename"], len(raw_body))

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=raw_body, headers=headers) as resp:
                result = await resp.json(content_type=None)

        if result.get("code") != 0:
            msg = f"Printer rejected job: {result}"
            log.error("Job %d: %s", job_id, msg)
            db.set_status(job_id, "error", msg)
            return

        db.set_status(job_id, "sent")
        # Remember what's on the printer, so we can tell whose print it is.
        users_db.set_setting("current_job_id", str(job_id))
        log.info("Job %d sent OK", job_id)

    except Exception as exc:
        msg = str(exc)
        log.exception("_dispatch_job failed for job %d", job_id)
        db.set_status(job_id, "error", msg)


# ---------------------------------------------------------------------------
# Queue management
# ---------------------------------------------------------------------------

@app.get("/queue", tags=["Queue"], summary="List your jobs (admins see everyone's)")
async def get_queue(include_deleted: bool = False, user: dict = Depends(current_user)) -> dict[str, Any]:
    """
    Your jobs. Admins get everyone's, but another user's job comes without
    its name or file details (`hidden: true`) unless the
    `admins_see_other_prints` setting is on.
    """
    jobs = db.list_jobs(
        include_deleted=include_deleted,
        owner_id=queue_scope(user),
    )

    # Fetch live IFS slot colours from the printer and patch them into the
    # material_mappings so the UI always shows the current filament colours,
    # even if spools were swapped since the job was uploaded.
    live_slots: dict[int, dict] = {}
    if settings.PRINTER_IP:
        try:
            result = await printer_link.proxy("/detail", {
                "serialNumber": settings.PRINTER_SERIAL,
                "checkCode":    settings.PRINTER_CHECK_CODE,
            })
            for slot in result.get("detail", {}).get("matlStationInfo", {}).get("slotInfos", []):
                slot_id = slot.get("slotIndex") or slot.get("slotId")
                if slot_id is not None:
                    live_slots[int(slot_id)] = slot
        except Exception:
            pass  # printer offline — return stored colours as-is

    if live_slots:
        for job in jobs:
            mappings = job.get("material_mappings") or []
            for m in mappings:
                slot = live_slots.get(int(m.get("slotId", -1)))
                if slot:
                    m["slotMaterialColor"] = slot.get("materialColor", m.get("slotMaterialColor"))
                    m["materialName"] = slot.get("materialType", m.get("materialName"))

    jobs = [present_job(j, user) for j in jobs]
    return {"jobs": jobs, "count": len(jobs)}



# ---------------------------------------------------------------------------
# MJPEG camera stream relay
# ---------------------------------------------------------------------------
# The AD5X camera only accepts one connection at a time. We connect once and
# fan the stream out to every client via per-client asyncio queues. The relay
# splits the upstream stream into JPEG frames (app/camera.py), so every viewer
# gets the same boundary whatever the source, and a slow viewer (say, over HA
# ingress) skips frames instead of being dropped.

_stream_clients: set[asyncio.Queue] = set()
# How often an open camera stream re-checks that its viewer may still watch.
_CAMERA_RECHECK_SECONDS = 10
_stream_task:    asyncio.Task | None = None
_stream_url:     str | None = None
# Frames a viewer may fall behind by before it skips to the newest.
_CLIENT_FRAME_BACKLOG = 2


def _offer_frame(q: asyncio.Queue, frame: bytes) -> None:
    """Queue a frame for one viewer, dropping its oldest if it is behind."""
    while True:
        try:
            q.put_nowait(frame)
            return
        except asyncio.QueueFull:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass


async def _fetch_stream_url() -> str | None:
    """
    Return the camera stream URL.
    If CAMERA_STREAM_URL is configured use that directly — no printer call needed.
    Otherwise fetch from the printer's /detail endpoint.
    """
    if settings.CAMERA_STREAM_URL:
        return settings.CAMERA_STREAM_URL
    try:
        result = await printer_link.proxy("/detail", {
            "serialNumber": settings.PRINTER_SERIAL,
            "checkCode":    settings.PRINTER_CHECK_CODE,
        })
        url = result.get("detail", {}).get("cameraStreamUrl", "")
        return url if url else None
    except Exception:
        return None


async def _stream_relay() -> None:
    """
    Connect to the camera MJPEG stream once and broadcast each chunk
    to all connected client queues. Reconnects automatically on failure.
    """
    global _stream_url

    while True:
        if not _stream_clients:
            await asyncio.sleep(1)
            continue

        if not _stream_url:
            _stream_url = await _fetch_stream_url()
            if not _stream_url:
                log.warning("Camera stream URL not available — retrying in 5s")
                await asyncio.sleep(5)
                continue

        log.info("Camera relay: connecting to %s (%d client(s))", _stream_url, len(_stream_clients))
        try:
            timeout = aiohttp.ClientTimeout(total=None, connect=5, sock_read=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(_stream_url) as resp:
                    if resp.status != 200:
                        log.warning("Camera returned %d — retrying in 5s", resp.status)
                        await asyncio.sleep(5)
                        continue

                    ct = resp.headers.get("Content-Type", "")
                    log.info("Camera Content-Type: %s", ct)
                    parser = camera.MjpegParser(ct)
                    frames_seen = 0

                    async for chunk in resp.content.iter_any():
                        if not chunk:
                            continue
                        for frame in parser.feed(chunk):
                            if not frames_seen:
                                log.info("Camera relay: first frame (%d bytes)", len(frame))
                            frames_seen += 1
                            for q in list(_stream_clients):
                                _offer_frame(q, frame)
                        if not _stream_clients:
                            log.info("Camera relay: no clients, disconnecting")
                            return
                    log.warning("Camera stream ended after %d frame(s) — reconnecting in 2s", frames_seen)
                    await asyncio.sleep(2)

        except Exception as exc:
            log.warning("Camera relay disconnected (%s) — reconnecting in 2s", exc)
            await asyncio.sleep(2)


def _ensure_relay_running() -> None:
    global _stream_task
    if _stream_task is None or _stream_task.done():
        _stream_task = asyncio.create_task(_stream_relay())


# Long enough to connect to the camera and get a frame.
_SNAPSHOT_SECONDS = 10


async def camera_snapshot() -> bytes | None:
    """
    One JPEG from the camera, or None if it doesn't answer. Goes through the
    relay, because the printer's camera only takes one connection.
    """
    q: asyncio.Queue = asyncio.Queue(maxsize=_CLIENT_FRAME_BACKLOG)
    _stream_clients.add(q)
    _ensure_relay_running()
    try:
        return await asyncio.wait_for(q.get(), timeout=_SNAPSHOT_SECONDS)
    except asyncio.TimeoutError:
        log.warning("No picture from the camera for a notification")
        return None
    finally:
        _stream_clients.discard(q)


@app.post("/auth/notifications/test", tags=["Auth"], summary="Send yourself a test notification")
async def test_notifications(user: dict = Depends(current_user)) -> dict[str, Any]:
    """With a camera picture, if you may watch the camera right now."""
    if not user["notify_urls"]:
        raise HTTPException(status_code=409, detail="Save a URL first")
    try:
        may_watch = bool(settings.PRINTER_IP) and await access.may_now(who(user), access.VIEW_CAMERA)
    except HTTPException:
        may_watch = False  # printer off, so we can't tell whose print it is
    picture = await camera_snapshot() if may_watch else None
    failed = await notify.send(user["notify_urls"], "Print queue test",
                               "Your print notifications will arrive here.", picture=picture)
    if failed:
        raise HTTPException(status_code=502, detail=f"Couldn't send to {', '.join(failed)}")
    return {"sent": len(user["notify_urls"]), "picture": picture is not None}


@app.get("/printer/stream/debug", tags=["Printer"], summary="Debug info for the camera stream (admin)")
async def camera_stream_debug(_admin: dict = Depends(require_admin)) -> dict[str, Any]:
    """
    Connects to the camera and returns the raw response headers and first
    chunk of data (hex + text) without relaying anything to clients.
    Use this to diagnose stream compatibility issues.
    """
    url = await _fetch_stream_url()
    if not url:
        return {"error": "Could not fetch stream URL from printer /detail"}

    result: dict[str, Any] = {"url": url}
    try:
        timeout = aiohttp.ClientTimeout(total=5, connect=3)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                result["status"] = resp.status
                result["headers"] = dict(resp.headers)
                result["content_type"] = resp.headers.get("Content-Type", "")

                # Read the first 2KB to show what the stream looks like
                chunk = await resp.content.read(2048)
                result["first_bytes_hex"]  = chunk.hex()
                result["first_bytes_text"] = chunk.decode("latin-1", errors="replace")
                result["first_bytes_len"]  = len(chunk)

                # Try to extract the boundary from the data itself
                import re
                boundaries = re.findall(rb'--([^\r\n]+)', chunk[:512])
                result["boundaries_found"] = [b.decode("latin-1") for b in boundaries]

    except Exception as exc:
        result["error"] = str(exc)

    return result


@app.get("/printer/stream", tags=["Printer"], summary="MJPEG camera stream (multi-client relay)")
async def camera_stream(request: Request, parts: bool = False) -> StreamingResponse:
    """
    Relay the printer's MJPEG camera stream to multiple clients simultaneously.
    The camera only accepts one connection — this endpoint fans it out to all
    connected clients.

    Compatible with browsers (`<img src="/printer/stream">`), VLC, and
    applications like PrinterGuard. Users can watch it during their own
    prints, or always if an admin granted `view_camera`. Apps that can't log
    in can pass an API token: `/printer/stream?token=pq_...`.

    `?parts=1` sends the same bytes as `application/octet-stream`, for the
    web UI, which splits the frames itself. Home Assistant ingress drops the
    boundary from a multipart Content-Type (so an `<img>` can't play it) and
    compresses multipart responses, but passes octet-stream through as is.
    """
    if not settings.PRINTER_IP:
        raise HTTPException(status_code=503, detail="Printer not configured")
    user = current_user(request)
    await access.require_now(user, access.VIEW_CAMERA)

    q: asyncio.Queue = asyncio.Queue(maxsize=_CLIENT_FRAME_BACKLOG)
    _stream_clients.add(q)
    _ensure_relay_running()

    async def still_allowed() -> bool:
        # The print on the bed, or the user's permissions, may have changed.
        fresh = users_db.get_user(user["id"])
        try:
            return bool(fresh and not fresh["disabled"]
                        and await access.may_now(who(fresh), access.VIEW_CAMERA))
        except HTTPException:
            return False

    async def generate():
        next_check = time.monotonic() + _CAMERA_RECHECK_SECONDS
        try:
            while True:
                chunk = await asyncio.wait_for(q.get(), timeout=15)
                if chunk is None:
                    break
                if time.monotonic() >= next_check:
                    if not await still_allowed():
                        break
                    next_check = time.monotonic() + _CAMERA_RECHECK_SECONDS
                yield camera.part(chunk)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        finally:
            _stream_clients.discard(q)

    return StreamingResponse(
        generate(),
        media_type="application/octet-stream" if parts else camera.CONTENT_TYPE,
        headers={
            "Cache-Control":      "no-cache, no-store, must-revalidate",
            "Pragma":             "no-cache",
            "Expires":            "0",
            "X-Accel-Buffering":  "no",       # disable nginx buffering
            "Access-Control-Allow-Origin": "*", # allow PrinterGuard/external apps
            "Connection":         "close",
        },
    )


@app.get("/printer/thumbnail", tags=["Printer"], summary="Current print thumbnail (HTTPS-safe proxy)")
async def printer_thumbnail(user: dict = Depends(current_user)) -> Response:
    """
    Proxy the current print thumbnail from the printer.
    The printer serves it over plain HTTP which browsers block when the UI
    is served over HTTPS (mixed content). This endpoint fetches it server-side
    and re-serves it over the same HTTPS connection as the UI.

    Only the print's owner, admins and users granted `see_other_prints` can see it.
    """
    if not settings.PRINTER_IP:
        raise HTTPException(status_code=404, detail="Printer not configured")
    await access.require_now(user, access.SEE_OTHER_PRINTS)
    url = f"http://{settings.PRINTER_IP}:8898/getThum"
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    raise HTTPException(status_code=404, detail="No thumbnail available")
                data = await resp.read()
                content_type = resp.headers.get("Content-Type", "image/jpeg")
                return Response(content=data, media_type=content_type)
    except aiohttp.ClientError as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach printer: {exc}")


@app.get("/server/info", tags=["Utility"], summary="OrcaSlicer connection details for this proxy")
async def server_info(request: Request, user: dict = Depends(current_user)) -> dict[str, Any]:
    """
    Returns the connection details the user should enter in OrcaSlicer
    (i.e. this proxy server's details, not the printer's). The check code is
    the user's own slicer code, which is how uploads land in their queue.
    """
    host = request.headers.get("host", "").split(":")[0]
    port = request.url.port or 8898
    info: dict[str, Any] = {
        "proxy": {
            "host": host,
            "port": port,
            "serial": settings.PRINTER_SERIAL,
            "check_code": user["slicer_code"],
        },
    }
    if user["is_admin"]:
        info["printer"] = {"ip": settings.PRINTER_IP, "serial": settings.PRINTER_SERIAL}
    return info


@app.post("/printer/control", tags=["Printer"], summary="Send a control command to the printer")
async def printer_control(body: ControlRequest, user: dict = Depends(current_user)) -> JSONResponse:
    """
    Send a control command to the printer.

    Common commands:

    | cmd | args | Description |
    |-----|------|-------------|
    | `jobCtl_cmd` | `{"action": "pause"}` | Pause current print |
    | `jobCtl_cmd` | `{"action": "continue"}` | Resume paused print |
    | `jobCtl_cmd` | `{"action": "cancel"}` | Cancel current print |
    | `stateCtrl_cmd` | `{"action": "setClearPlatform"}` | Confirm bed is empty |
    | `lightControl_cmd` | `{"status": "open"}` | Turn light on |
    | `lightControl_cmd` | `{"status": "close"}` | Turn light off |

    These are for the current print's owner and admins, and for users an
    admin has granted `light`, `clear_bed` (confirm bed is empty) or
    `control_prints` (pause, resume, cancel).
    """
    if not await access.may_send_command(who(user), body.cmd, body.args):
        raise HTTPException(status_code=403, detail=access.FORBIDDEN)
    result = await printer_link.proxy("/control", {
        "serialNumber": settings.PRINTER_SERIAL,
        "checkCode":    settings.PRINTER_CHECK_CODE,
        "payload": {
            "cmd":  body.cmd,
            "args": body.args,
        },
    })
    return JSONResponse(result)


@app.post("/printer/error/dismiss", tags=["Printer"], summary="Dismiss the error the printer is showing")
async def dismiss_printer_error(user: dict = Depends(current_user)) -> dict[str, Any]:
    """
    Clear the printer's current error, as FlashForge's slicer does. For the
    print's owner, admins, and users granted `control_prints`.

    Codes we can't explain are refused: some of them ask a question that has
    to be answered on the printer.
    """
    detail = await printer_link.detail()
    if not access.may(who(user), access.CONTROL_PRINTS, detail):
        raise HTTPException(status_code=403, detail=access.FORBIDDEN)
    code = detail.get("errorCode", "")
    if not code:
        raise HTTPException(status_code=409, detail="The printer isn't showing an error")
    if describe(code) is None:
        raise HTTPException(status_code=409, detail=f"Dismiss {code} on the printer's own screen")
    # The firmware only clears the error if the code still matches.
    result = await printer_link.proxy("/control", {
        **printer_link.printer_auth(),
        "payload": {"cmd": "errorCodeCtrl_cmd", "args": {"action": "clearErrorCode", "errorCode": code}},
    })
    if result.get("code") != 0:
        raise HTTPException(status_code=502, detail=result.get("message", "Printer didn't dismiss the error"))
    return {"success": True, "error_code": code}


@app.post("/printer/temperature", tags=["Printer"], summary="Set bed and nozzle target temperatures")
async def set_printer_temperature(
    body: TemperatureControlRequest, _user: dict = Depends(require_permission(access.SET_TEMPERATURE))
) -> dict[str, Any]:
    """
    Set either heater independently while the printer is idle.

    Omitted values are left unchanged. Use -100 to turn an individual heater off.
    """
    if body.bed_temp is None and body.nozzle_temp is None:
        raise HTTPException(status_code=422, detail="Set at least one temperature")

    if body.bed_temp is not None and body.bed_temp != -100 and not 0 <= body.bed_temp <= 100:
        raise HTTPException(status_code=422, detail="Bed temperature must be between 0 and 100°C, or -100 to turn it off")
    if body.nozzle_temp is not None and body.nozzle_temp != -100 and not 0 <= body.nozzle_temp <= 265:
        raise HTTPException(status_code=422, detail="Nozzle temperature must be between 0 and 265°C, or -100 to turn it off")

    raw = await printer_link.proxy("/detail", {
        "serialNumber": settings.PRINTER_SERIAL,
        "checkCode": settings.PRINTER_CHECK_CODE,
    })
    detail = raw.get("detail", {})
    status = str(detail.get("status", "")).lower()
    if status not in {"ready", "idle", "completed", "cancel"}:
        raise HTTPException(status_code=409, detail="Temperature controls are only available when the printer is idle")

    args: dict[str, int] = {}
    if body.bed_temp is not None:
        args["platform"] = body.bed_temp
    if body.nozzle_temp is not None:
        args["rightNozzle"] = body.nozzle_temp

    result = await printer_link.proxy("/control", {
        "serialNumber": settings.PRINTER_SERIAL,
        "checkCode": settings.PRINTER_CHECK_CODE,
        "payload": {"cmd": "temperatureCtl_cmd", "args": args},
    })
    if result.get("code") != 0:
        raise HTTPException(status_code=502, detail=result.get("message", "Printer rejected temperature settings"))
    return {"success": True, "bed_temp": body.bed_temp, "nozzle_temp": body.nozzle_temp, "printer_response": result}


# printerCtl_cmd takes every value at once; this one means "leave it as it is".
_NO_CHANGE = -200
# A mistyped Z offset can drive the nozzle into the bed, so move it a little at a time.
_MAX_Z_STEP = 0.5


@app.post("/printer/adjust", tags=["Printer"], summary="Change speed, Z offset or fans during a print")
async def adjust_print(body: PrintAdjustRequest, user: dict = Depends(current_user)) -> dict[str, Any]:
    """
    Adjust the running print. For its owner, admins, and users granted
    `control_prints`. The Z offset may move by at most 0.5 mm per request.
    """
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Set at least one value")

    detail = await printer_link.detail()
    if not access.may(who(user), access.CONTROL_PRINTS, detail):
        raise HTTPException(status_code=403, detail=access.FORBIDDEN)
    if str(detail.get("status", "")).lower() != "printing":
        raise HTTPException(status_code=409, detail="These can only be changed while printing")
    if body.z_offset is not None:
        current = float(detail.get("zAxisCompensation") or 0)
        if abs(body.z_offset - current) > _MAX_Z_STEP + 1e-6:
            raise HTTPException(status_code=422, detail=f"Change the Z offset by at most {_MAX_Z_STEP} mm at a time")

    result = await printer_link.proxy("/control", {
        **printer_link.printer_auth(),
        "payload": {"cmd": "printerCtl_cmd", "args": {
            "zAxisCompensation": changes.get("z_offset", _NO_CHANGE),
            "speed":             changes.get("speed", _NO_CHANGE),
            "chamberFan":        changes.get("chamber_fan", _NO_CHANGE),
            "coolingFan":        changes.get("cooling_fan", _NO_CHANGE),
        }},
    })
    if result.get("code") != 0:
        raise HTTPException(status_code=502, detail=result.get("message", "Printer rejected the change"))
    return {"success": True, **changes}


@app.get("/printer/detail", tags=["Printer"], summary="Full raw detail response from printer (admin)")
async def printer_detail(_admin: dict = Depends(require_admin)) -> JSONResponse:
    """Return the full live /detail response from the printer."""
    result = await printer_link.proxy("/detail", {
        "serialNumber": settings.PRINTER_SERIAL,
        "checkCode":    settings.PRINTER_CHECK_CODE,
    })
    return JSONResponse(result)


@app.get("/printer/filaments/palette", tags=["Printer"], summary="Colours the AD5X can show for an IFS slot")
async def filament_palette() -> dict[str, Any]:
    """The 24 slot colours the printer's screen can draw. Other colours are snapped to the nearest one."""
    return {"colors": [{"name": name, "hex": hex_colour} for name, hex_colour in AD5X_PALETTE]}


@app.post("/printer/filaments/config", tags=["Printer"], summary="Configure IFS slot material and colour")
async def configure_filament(
    body: FilamentConfigRequest, _user: dict = Depends(require_permission(access.CHANGE_FILAMENT))
) -> dict[str, Any]:
    """Set the material and RGB metadata for one of the four AD5X IFS slots."""
    if body.slot not in range(1, 5):
        raise HTTPException(status_code=422, detail="Slot must be between 1 and 4")

    material = body.material_name.strip().upper()
    allowed_materials = {"PLA", "ABS", "PETG", "TPU", "PLA-CF", "PETG-CF", "SILK"}
    if material not in allowed_materials:
        raise HTTPException(status_code=422, detail="Unsupported material type")

    try:
        colour = snap_to_ad5x_palette(body.color)
    except ValueError:
        raise HTTPException(status_code=422, detail="Colour must be a six-digit hex value")

    raw = await printer_link.proxy("/detail", {
        "serialNumber": settings.PRINTER_SERIAL,
        "checkCode": settings.PRINTER_CHECK_CODE,
    })
    detail = raw.get("detail", {})
    if not detail.get("hasMatlStation"):
        raise HTTPException(status_code=409, detail="The printer does not report an IFS material station")

    status = str(detail.get("status", "")).lower()
    matl = detail.get("matlStationInfo", {})
    if status not in {"ready", "idle", "completed", "cancel"}:
        raise HTTPException(status_code=409, detail="Filament settings require an idle printer")
    if matl.get("stateAction", 0):
        raise HTTPException(status_code=409, detail="Wait for the current IFS operation to finish")

    result = await printer_link.proxy("/control", {
        "serialNumber": settings.PRINTER_SERIAL,
        "checkCode": settings.PRINTER_CHECK_CODE,
        "payload": {
            "cmd": "msConfig_cmd",
            # The firmware wants "#RRGGBB" with the "#", and only draws the
            # slot colour when it exactly matches one of its palette entries.
            "args": {"slot": body.slot, "mt": material, "rgb": colour},
        },
    })
    if result.get("code") != 0:
        raise HTTPException(status_code=502, detail=result.get("message", "Printer rejected filament settings"))
    return {"success": True, "slot": body.slot, "material_name": material, "color": colour}


# matlStationInfo.stateAction, from FlashForge's slicer: 0 idle, 1 loading,
# 2 unloading, 3 cancelling, 4 printing, 5 busy, 6 paused.
IFS_LOADING, IFS_UNLOADING = 1, 2


@app.post("/printer/filaments/action", tags=["Printer"], summary="Load, unload, or cancel an IFS operation")
async def filament_action(
    body: FilamentActionRequest, _user: dict = Depends(require_permission(access.CHANGE_FILAMENT))
) -> dict[str, Any]:
    """Run an AD5X IFS load/unload operation. The printer performs heating and feed sequencing."""
    action = body.action.strip().lower()
    action_codes = {"load": 0, "unload": 1, "cancel": 2}
    if action not in action_codes:
        raise HTTPException(status_code=422, detail="Action must be load, unload, or cancel")
    if action == "cancel":
        slot = 0
    else:
        if body.slot not in range(1, 5):
            raise HTTPException(status_code=422, detail="Slot must be between 1 and 4")
        slot = body.slot

    raw = await printer_link.proxy("/detail", {
        "serialNumber": settings.PRINTER_SERIAL,
        "checkCode": settings.PRINTER_CHECK_CODE,
    })
    detail = raw.get("detail", {})
    if not detail.get("hasMatlStation"):
        raise HTTPException(status_code=409, detail="The printer does not report an IFS material station")

    status = str(detail.get("status", "")).lower()
    matl = detail.get("matlStationInfo", {})
    state_action = int(matl.get("stateAction", 0) or 0)
    if action == "cancel":
        # Anything else, such as 4 (printing), isn't a load or unload to cancel.
        if state_action not in (IFS_LOADING, IFS_UNLOADING):
            raise HTTPException(status_code=409, detail="There is no load or unload to cancel")
    else:
        if status not in {"ready", "idle", "completed", "cancel"}:
            raise HTTPException(status_code=409, detail="Filament actions require an idle printer")
        if state_action:
            raise HTTPException(status_code=409, detail="Another IFS operation is already in progress")
        slot_info = next((item for item in matl.get("slotInfos", []) if int(item.get("slotId", 0)) == slot), None)
        if not slot_info or not slot_info.get("hasFilament"):
            raise HTTPException(status_code=409, detail=f"Slot {slot} does not have filament detected")

    result = await printer_link.proxy("/control", {
        "serialNumber": settings.PRINTER_SERIAL,
        "checkCode": settings.PRINTER_CHECK_CODE,
        "payload": {
            "cmd": "ms_cmd",
            "args": {"slot": slot, "action": action_codes[action]},
        },
    })
    if result.get("code") != 0:
        raise HTTPException(status_code=502, detail=result.get("message", "Printer rejected IFS operation"))
    return {"success": True, "action": action, "slot": slot, "printer_response": result}


@app.get("/queue/status", tags=["Queue"], summary="Live printer state and next queued job")
async def queue_status(user: dict = Depends(current_user)) -> dict[str, Any]:
    """
    `next_job` is the job that prints next, shown only to its owner and
    admins (hidden as in /queue). If this user may not see the current print, its name and
    thumbnail are hidden (`print_hidden: true`); progress stays visible.
    `has_camera`, `can_light`, `can_control_print` and `can_clear_bed` say
    what they may do with it. `can` repeats /auth/me's, so permission
    changes reach an open page without a reload.
    """
    scope = queue_scope(user)
    next_job = db.next_queued_job()
    if next_job and scope is not None and next_job.get("owner_id") != scope:
        next_job = None
    next_job = present_job(next_job, user)
    queued_count = len(db.list_jobs(status="queued", owner_id=scope))

    printer_state: dict[str, Any] = {"state": "unknown"}
    if settings.PRINTER_IP:
        try:
            raw = await printer_link.proxy("/detail", {
                "serialNumber": settings.PRINTER_SERIAL,
                "checkCode":    settings.PRINTER_CHECK_CODE,
            })
            detail = raw.get("detail", {})
            printer_state = {
                "state":              detail.get("status", "unknown"),
                "file":               detail.get("printFileName", ""),
                "thumb_url":          "/printer/thumbnail" if detail.get("printFileThumbUrl") else "",
                "progress":           detail.get("printProgress", 0),
                "current_layer":      detail.get("printLayer", 0),
                "total_layers":       detail.get("targetPrintLayer", 0),
                "remaining_time":     detail.get("estimatedTime", 0),
                "print_duration":     detail.get("printDuration", 0),
                "nozzle_temp":        detail.get("rightTemp", 0),
                "nozzle_target":      detail.get("rightTargetTemp", 0),
                "bed_temp":           detail.get("platTemp", 0),
                "bed_target":         detail.get("platTargetTemp", 0),
                "chamber_temp":       detail.get("chamberTemp", 0),
                "print_speed":        detail.get("printSpeedAdjust", 100),
                "current_speed":      detail.get("currentPrintSpeed", 0),
                "cooling_fan":        detail.get("coolingFanSpeed", 0),
                "chamber_fan":        detail.get("chamberFanSpeed", 0),
                "light":              detail.get("lightStatus", "close"),
                "z_offset":           detail.get("zAxisCompensation", 0),
                "error_code":         detail.get("errorCode", ""),
                "error":              describe(detail.get("errorCode", "")),
                "door_open":          detail.get("doorStatus", "close") == "open",
                "has_camera":         bool(settings.CAMERA_STREAM_URL or detail.get("cameraStreamUrl")),
                "estimated_right_len": detail.get("estimatedRightLen", 0),
                "cumulative_filament": detail.get("cumulativeFilament", 0),
                "cumulative_time":    detail.get("cumulativePrintTime", 0),
                "firmware":           detail.get("firmwareVersion", ""),
                "has_matl_station":   detail.get("hasMatlStation", False),
                "current_slot":       detail.get("matlStationInfo", {}).get("currentSlot"),
                "ifs_state_action":   detail.get("matlStationInfo", {}).get("stateAction", 0),
                "ifs_state_step":     detail.get("matlStationInfo", {}).get("stateStep", 0),
                "ifs_current_load_slot": detail.get("matlStationInfo", {}).get("currentLoadSlot", 0),
                "slot_infos":         detail.get("matlStationInfo", {}).get("slotInfos", []),
            }
            current = access.current_print_job(detail)
            w = who(user)
            own = access.owns_current_print(w, detail)
            rights = access.print_rights(w, detail)
            printer_state["is_own_print"] = own
            printer_state["can_control_print"] = rights[access.CONTROL_PRINTS]
            printer_state["can_clear_bed"] = rights[access.CLEAR_BED]
            printer_state["can_light"] = rights[access.LIGHT]
            printer_state["has_camera"] = printer_state["has_camera"] and rights[access.VIEW_CAMERA]
            printer_state["current_job_id"] = current["id"] if current and own else None
            if current and (w.is_admin or w.may(access.SEE_OTHER_PRINTS)):
                printer_state["owner"] = current.get("owner_username")
            printer_state["print_hidden"] = bool(printer_state["file"]) and not rights[access.SEE_OTHER_PRINTS]
            if printer_state["print_hidden"]:
                printer_state["file"] = "Another user's print"
                printer_state["thumb_url"] = ""
        except HTTPException:
            printer_state = {"state": "offline"}

    return {
        "printer":      printer_state,
        "next_job":     next_job,
        "queued_count": queued_count,
        "can":          access.capabilities(user),
    }


@app.post("/queue/reorder", tags=["Queue"], summary="Reorder queued jobs")
async def reorder_queue(body: ReorderRequest, user: dict = Depends(current_user)) -> dict[str, Any]:
    """
    Supply a list of job IDs in the desired order — first ID will print next.
    Only queued jobs are repositioned; other statuses are ignored.

    A regular user only reorders their own jobs, within the places in the
    queue they already hold. Admins reorder the whole queue.
    """
    order = body.order
    if not isinstance(order, list) or not all(isinstance(i, int) for i in order):
        raise HTTPException(status_code=422, detail="order must be a list of integers")
    db.reorder_queue(order, owner_id=queue_scope(user))
    return {"reordered": True, "order": order}


@app.post("/queue/next", tags=["Queue"], summary="Send the next queued job to the printer (admin)")
async def send_next_job(user: dict = Depends(require_admin)) -> dict[str, Any]:
    """
    Dispatch the next queued job to the printer. Called from Home Assistant
    with an admin's API token: `Authorization: Bearer pq_...`.
    """
    job = db.next_queued_job()
    if not job:
        raise HTTPException(status_code=409, detail="Queue is empty")

    await _dispatch_job(job)

    job = db.get_job(job["id"])
    if job["status"] == "error":
        raise HTTPException(status_code=502, detail=job.get("error", "Printer error"))

    return {"success": True, "job": present_job(job, user)}


class UpdateMappingsRequest(BaseModel):
    material_mappings: list = Field(..., description="Updated material mappings list")


@app.post("/queue/{job_id}/mappings", tags=["Queue"], summary="Update material mappings for a queued job")
async def update_mappings(
    job_id: int, body: UpdateMappingsRequest, user: dict = Depends(current_user)
) -> dict[str, Any]:
    """
    Update the IFS slot assignments for a queued job before it's sent.

    materialMappings is stored as a base64 header in raw_headers — we update
    that so the correct mappings are used when the job is dispatched.
    """
    job = owned_job(job_id, user)
    if job["status"] != "queued":
        raise HTTPException(status_code=400, detail="Can only update mappings on queued jobs")

    mappings = body.material_mappings

    # Update the DB record
    if not db.update_material_mappings(job_id, mappings):
        raise HTTPException(status_code=400, detail="Failed to update — job may no longer be queued")

    # Also update the materialMappings header in raw_headers so dispatch
    # sends the correct value (it re-encodes from the DB mappings anyway,
    # but keep raw_headers consistent)
    raw_headers = job.get("raw_headers") or {}
    raw_headers["materialmappings"] = base64.b64encode(
        json.dumps(mappings).encode()
    ).decode()
    db.update_raw_headers(job_id, raw_headers)

    return {"updated": True, "job": present_job(db.get_job(job_id), user)}


@app.post("/queue/{job_id}/requeue", tags=["Queue"], summary="Move a job back to queued")
async def requeue_job(job_id: int, user: dict = Depends(current_user)) -> dict[str, Any]:
    """Move any job back to queued status so it will be picked up by Send Next."""
    job = owned_job(job_id, user)
    if job["status"] != "queued" and access.queue_full(who(user)):
        raise HTTPException(status_code=409, detail=access.queue_full_message(who(user)))
    db.requeue_job(job_id)
    return {"requeued": True, "job": present_job(db.get_job(job_id), user)}


@app.post("/queue/{job_id}/send", tags=["Queue"], summary="Immediately dispatch a specific job")
async def send_specific_job(job_id: int, user: dict = Depends(current_user)) -> dict[str, Any]:
    """
    Immediately dispatch a specific job to the printer.

    Admins can send any job, regardless of queue position or printer state.
    A regular user can send their own job only when the printer is idle and
    no one else's job is ahead of it (unless granted `jump_queue`).
    """
    job = owned_job(job_id, user)
    if job["status"] == "deleted":
        raise HTTPException(status_code=400, detail="Cannot send a deleted job")
    if not user["is_admin"]:
        if not access.has(user, access.JUMP_QUEUE) and not access.is_next_in_line(job_id):
            raise HTTPException(status_code=409, detail="Another job is ahead of this one in the queue")
        if not await _printer_is_idle():
            raise HTTPException(status_code=409, detail="The printer is busy")

    # Force status back to queued so _dispatch_job can update it properly
    db.requeue_job(job_id)
    job = db.get_job(job_id)

    await _dispatch_job(job)

    job = db.get_job(job_id)
    if job["status"] == "error":
        raise HTTPException(status_code=502, detail=job.get("error", "Printer error"))

    return {"success": True, "job": present_job(job, user)}


@app.get("/queue/{job_id}/thumbnail", tags=["Queue"], summary="Thumbnail extracted from the job 3MF")
async def job_thumbnail(job_id: int, user: dict = Depends(current_user)) -> Response:
    """Return the plate thumbnail PNG extracted from the job's .gcode.3mf."""
    job = owned_job(job_id, user)
    if not access.sees_job(job, user):
        raise HTTPException(status_code=403, detail=access.FORBIDDEN)
    gcode_path = job.get("gcode_path")
    if not gcode_path:
        raise HTTPException(status_code=404, detail="No file saved for this job")
    png = extract_thumbnail(gcode_path)
    if not png:
        raise HTTPException(status_code=404, detail="No thumbnail in this file")
    return Response(content=png, media_type="image/png")


@app.delete("/queue/{job_id}", tags=["Queue"], summary="Soft-delete a job")
async def delete_job(job_id: int, user: dict = Depends(current_user)) -> dict[str, Any]:
    owned_job(job_id, user)
    db.delete_job(job_id)
    return {"deleted": True, "job_id": job_id}


@app.post("/queue/clear", tags=["Queue"], summary="Soft-delete your queued and errored jobs")
async def clear_queue(
    everyone: bool = Query(False, alias="all"), user: dict = Depends(current_user)
) -> dict[str, Any]:
    """
    Soft-delete your queued (and errored) jobs that haven't been sent.
    Admins can pass `?all=true` to clear everyone's.
    """
    if everyone and not user["is_admin"]:
        raise HTTPException(status_code=403, detail="Admin only")
    count = db.clear_queue(owner_id=None if everyone else user["id"])
    return {"cleared": count}


@app.post("/queue/cleanup", tags=["Queue"], summary="Purge deleted rows and orphaned files from disk (admin)")
async def cleanup(_admin: dict = Depends(require_admin)) -> dict[str, Any]:
    """
    Delete body files on disk no longer referenced by active jobs,
    then hard-purge deleted rows from the DB.
    """
    active = db.active_file_paths()
    upload_dir = Path(settings.UPLOAD_DIR)
    removed_files: list[str] = []
    errors: list[str] = []

    if upload_dir.exists():
        for f in upload_dir.iterdir():
            if not f.is_file():
                continue
            if str(f) not in active:
                try:
                    f.unlink()
                    removed_files.append(f.name)
                    log.info("Cleanup: removed %s", f.name)
                except OSError as exc:
                    errors.append(f"{f.name}: {exc}")

    purged_rows = db.hard_delete_deleted_jobs()
    log.info("Cleanup: purged %d deleted rows, removed %d files", purged_rows, len(removed_files))
    return {"removed_files": removed_files, "purged_rows": purged_rows, "errors": errors}


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse, tags=["Utility"], summary="Web UI", include_in_schema=False)
async def ui() -> HTMLResponse:
    """Serve the queue management UI."""
    ui_path = Path(__file__).parent / "ui.html"
    if not ui_path.exists():
        raise HTTPException(status_code=404, detail="UI not built. See ui.html.")
    return HTMLResponse(ui_path.read_text())



@app.get("/health", tags=["Utility"], summary="Health check")
async def health() -> dict[str, str]:
    return {"status": "ok"}