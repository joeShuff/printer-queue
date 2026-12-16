"""
Backup and restore: the whole DATA_DIR (queue.db + uploads/) as one zip.

Export is how you move to another install, e.g. from the Docker image to the
Home Assistant add-on. A big install takes a while to zip, so an export is a
background job: POST /admin/exports starts one, GET /admin/exports lists them
with a download link once ready. Zips are deleted after EXPORT_RETENTION_DAYS;
the row stays as history.

Import replaces everything on this install with the zip's contents. It works
for an admin, or before setup while there are no users yet, so a fresh
install can be restored instead of set up.
"""
import asyncio
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from . import auth, db, users_db
from .config import settings

log = logging.getLogger(__name__)
router = APIRouter()

DB_NAME = "queue.db"
UPLOADS = "uploads"
EXPORT_RETENTION_DAYS = 7
# A running export updates heartbeat_at as it goes. One that has been quiet
# this long died with its process (a restart) and is marked failed.
STALE_AFTER = 15 * 60


def migrate(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS exports (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            status       TEXT    NOT NULL,  -- running, ready, failed, expired, deleted
            created_at   REAL    NOT NULL,
            created_by   TEXT    NOT NULL DEFAULT '',
            finished_at  REAL,
            expires_at   REAL,
            heartbeat_at REAL,
            size         INTEGER NOT NULL DEFAULT 0,
            files_done   INTEGER NOT NULL DEFAULT 0,
            files_total  INTEGER NOT NULL DEFAULT 0,
            error        TEXT
        )
        """
    )
    conn.commit()


def exports_dir() -> Path:
    return Path(settings.DATA_DIR) / "exports"


def _zip_path(export_id: int) -> Path:
    return exports_dir() / f"{export_id}.zip"


def _update(export_id: int, **fields: Any) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    with db._lock:
        conn = db.get_conn()
        conn.execute(f"UPDATE exports SET {sets} WHERE id = ?", (*fields.values(), export_id))
        conn.commit()


def _get(export_id: int) -> dict[str, Any] | None:
    row = db.get_conn().execute("SELECT * FROM exports WHERE id = ?", (export_id,)).fetchone()
    return dict(row) if row else None


def _public(e: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": e["id"], "status": e["status"], "created_at": e["created_at"],
        "created_by": e["created_by"], "finished_at": e["finished_at"],
        "expires_at": e["expires_at"], "size": e["size"],
        "files_done": e["files_done"], "files_total": e["files_total"], "error": e["error"],
        "filename": _download_name(e),
    }


def _download_name(e: dict[str, Any]) -> str:
    return time.strftime("printer-queue-backup-%Y%m%d-%H%M.zip", time.localtime(e["created_at"]))


def sweep(now: float | None = None) -> None:
    """Expire old zips and fail exports whose process died."""
    now = now or time.time()
    with db._lock:
        conn = db.get_conn()
        expired = conn.execute(
            "SELECT id FROM exports WHERE status = 'ready' AND expires_at <= ?", (now,)
        ).fetchall()
        for r in expired:
            _zip_path(r["id"]).unlink(missing_ok=True)
        conn.execute("UPDATE exports SET status = 'expired' WHERE status = 'ready' AND expires_at <= ?", (now,))
        stale = conn.execute(
            "SELECT id FROM exports WHERE status = 'running' AND heartbeat_at < ?", (now - STALE_AFTER,)
        ).fetchall()
        for r in stale:
            Path(str(_zip_path(r["id"])) + ".part").unlink(missing_ok=True)
        conn.execute(
            "UPDATE exports SET status = 'failed', error = 'Stopped part way, probably by a restart' "
            "WHERE status = 'running' AND heartbeat_at < ?", (now - STALE_AFTER,)
        )
        conn.commit()


async def sweeper() -> None:
    """Runs for the life of the app: expires zips hourly."""
    while True:
        try:
            await asyncio.to_thread(sweep)
        except Exception:
            log.exception("Export sweep failed")
        await asyncio.sleep(3600)


def _snapshot_db(dest: Path) -> None:
    """A consistent copy of the live database, even while it is in use."""
    with db._lock:
        target = sqlite3.connect(dest)
        try:
            db.get_conn().backup(target)
        finally:
            target.close()


def build_export(zip_path: Path, progress=lambda done, total: None) -> None:
    upload_dir = Path(settings.UPLOAD_DIR)
    files = sorted(f for f in upload_dir.iterdir() if f.is_file()) if upload_dir.is_dir() else []
    progress(0, len(files))
    with tempfile.TemporaryDirectory(dir=settings.DATA_DIR) as tmp:
        snap = Path(tmp) / DB_NAME
        _snapshot_db(snap)
        # In the backup, this install's zips (this one included) can't be
        # downloaded, so its export history shows them as expired.
        conn = sqlite3.connect(snap)
        try:
            conn.execute("UPDATE exports SET status = 'expired' WHERE status IN ('running', 'ready')")
            conn.commit()
        finally:
            conn.close()
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(snap, DB_NAME)
            for i, f in enumerate(files, 1):
                # 3MFs are already zipped; storing them saves CPU on small hosts
                zf.write(f, f"{UPLOADS}/{f.name}", compress_type=zipfile.ZIP_STORED)
                progress(i, len(files))


def _run_export(export_id: int) -> None:
    final = _zip_path(export_id)
    part = Path(str(final) + ".part")
    last = 0.0

    def progress(done: int, total: int) -> None:
        nonlocal last
        now = time.time()
        if done in (0, total) or now - last > 1:
            last = now
            _update(export_id, files_done=done, files_total=total, heartbeat_at=now)

    try:
        exports_dir().mkdir(parents=True, exist_ok=True)
        build_export(part, progress)
        os.replace(part, final)
        now = time.time()
        _update(export_id, status="ready", finished_at=now, heartbeat_at=now,
                expires_at=now + EXPORT_RETENTION_DAYS * 86400, size=final.stat().st_size)
        log.info("Export %d ready: %d bytes", export_id, final.stat().st_size)
    except Exception as exc:
        log.exception("Export %d failed", export_id)
        part.unlink(missing_ok=True)
        _update(export_id, status="failed", finished_at=time.time(), error=str(exc) or type(exc).__name__)


@router.post("/admin/exports", tags=["Admin"], status_code=202,
             summary="Start a backup export (queue, users and uploads) in the background")
async def start_export(request: Request) -> dict[str, Any]:
    admin = auth.require_admin(request)
    sweep()
    now = time.time()
    with db._lock:
        conn = db.get_conn()
        if conn.execute("SELECT 1 FROM exports WHERE status = 'running'").fetchone():
            raise HTTPException(status_code=409, detail="An export is already running")
        cur = conn.execute(
            "INSERT INTO exports (status, created_at, created_by, heartbeat_at) VALUES ('running', ?, ?, ?)",
            (now, admin["username"], now),
        )
        conn.commit()
        export_id = cur.lastrowid
    threading.Thread(target=_run_export, args=(export_id,), name=f"export-{export_id}", daemon=True).start()
    return {"export": _public(_get(export_id))}


@router.get("/admin/exports", tags=["Admin"], summary="Backup exports, newest first")
async def list_exports(request: Request) -> dict[str, Any]:
    auth.require_admin(request)
    sweep()
    rows = db.get_conn().execute("SELECT * FROM exports ORDER BY id DESC").fetchall()
    return {"exports": [_public(dict(r)) for r in rows], "retention_days": EXPORT_RETENTION_DAYS}


@router.get("/admin/exports/{export_id}/download", tags=["Admin"], summary="Download a finished export")
async def download_export(export_id: int, request: Request) -> FileResponse:
    auth.require_admin(request)
    sweep()
    e = _get(export_id)
    if e is None:
        raise HTTPException(status_code=404, detail="No such export")
    path = _zip_path(export_id)
    if e["status"] != "ready" or not path.exists():
        raise HTTPException(status_code=410, detail=f"This export is {e['status']}, so there is nothing to download")
    return FileResponse(path, media_type="application/zip", filename=_download_name(e))


@router.delete("/admin/exports/{export_id}", tags=["Admin"], summary="Delete an export's zip (the row stays as history)")
async def delete_export(export_id: int, request: Request) -> dict[str, Any]:
    auth.require_admin(request)
    e = _get(export_id)
    if e is None:
        raise HTTPException(status_code=404, detail="No such export")
    if e["status"] == "running":
        raise HTTPException(status_code=409, detail="Wait for the export to finish")
    _zip_path(export_id).unlink(missing_ok=True)
    if e["status"] == "ready":
        _update(export_id, status="deleted")
    return {"export": _public(_get(export_id))}


def _bad(msg: str) -> HTTPException:
    return HTTPException(status_code=400, detail=msg)


def _check_db(path: Path) -> None:
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        raise _bad("queue.db in the backup isn't a valid database")
    if ok != "ok" or "jobs" not in tables:
        raise _bad("queue.db in the backup isn't a print queue database")


MB = 1024 * 1024
CUT_OFF_HINT = (
    "Check the file is the same size as on the Backup page you exported it from, "
    "and download it again if not. If you're restoring through the Home Assistant "
    "sidebar, try again on port 8898 directly, e.g. http://homeassistant.local:8898."
)
# Files a desktop OS adds when you unzip and re-zip a backup.
_OS_JUNK = ("__MACOSX/", ".DS_Store", "Thumbs.db", "desktop.ini")


def _is_junk(name: str) -> bool:
    return name.startswith("__MACOSX/") or PurePosixPath(name).name in _OS_JUNK


def _mb(n: int) -> str:
    return f"{n / MB:.1f} MB" if n < 10 * MB else f"{n / MB:.0f} MB"


def _open_zip(zip_path: Path) -> zipfile.ZipFile:
    with open(zip_path, "rb") as f:
        starts_like_zip = f.read(4) == b"PK\x03\x04"
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        if starts_like_zip:
            raise _bad(f"That zip is incomplete: it stops part way through ({_mb(zip_path.stat().st_size)} arrived). "
                       + CUT_OFF_HINT)
        raise _bad("That file isn't a zip")
    # A whole backup's first entry is at the start of the file. A cut-off one
    # can still open, because the stored 3MFs inside it are zips too, and then
    # it looks like a zip of 3D/... and Metadata/... with no queue.db.
    infos = zf.infolist()
    if starts_like_zip and infos and min(i.header_offset for i in infos) > 0:
        zf.close()
        raise _bad(f"That zip is incomplete: it stops part way through ({_mb(zip_path.stat().st_size)} arrived), "
                   "so the list of files at its end is missing. " + CUT_OFF_HINT)
    return zf


def _backup_root(names: list[str]) -> str:
    """The folder the backup sits in: "" normally, or "name/" if someone
    unzipped the backup and zipped the folder again."""
    if DB_NAME in names:
        return ""
    roots = {n.split("/", 1)[0] for n in names}
    if len(roots) == 1 and (root := roots.pop() + "/") + DB_NAME in names:
        return root
    found = ", ".join(sorted({n.split("/", 1)[0] + ("/" if "/" in n else "") for n in names})[:5]) or "nothing"
    raise _bad(f"That zip isn't a print queue backup: there's no queue.db at its top level (it has {found})")


def _extract(zip_path: Path, staging: Path) -> int:
    """Unpack a backup into staging/, checking every name. Returns the upload count."""
    zf = _open_zip(zip_path)
    with zf:
        names = [i for i in zf.infolist() if not i.is_dir() and not _is_junk(i.filename)]
        root = _backup_root([i.filename for i in names])
        (staging / UPLOADS).mkdir(parents=True)
        uploads = 0
        for info in names:
            name = info.filename[len(root):] if info.filename.startswith(root) else info.filename
            p = PurePosixPath(name)
            if name == DB_NAME:
                dest = staging / DB_NAME
            elif len(p.parts) == 2 and p.parts[0] == UPLOADS and p.name not in ("", ".", ".."):
                dest = staging / UPLOADS / p.name
                uploads += 1
            else:
                raise _bad(f"Unexpected file in backup: {info.filename}")
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
    _check_db(staging / DB_NAME)
    return uploads


def _swap_in(staging: Path) -> None:
    """Replace the live database and uploads with the staged ones."""
    upload_dir = Path(settings.UPLOAD_DIR)
    with db._lock:
        if db._conn is not None:
            db._conn.close()
            db._conn = None
        for suffix in ("", "-journal", "-wal", "-shm"):
            Path(settings.DB_PATH + suffix).unlink(missing_ok=True)
        if upload_dir.exists():
            shutil.rmtree(upload_dir)
        os.replace(staging / DB_NAME, settings.DB_PATH)
        os.replace(staging / UPLOADS, upload_dir)
        # The zips here belong to the replaced data, and the backup's export
        # history points at zips on the other install.
        shutil.rmtree(exports_dir(), ignore_errors=True)
        # Reopen now: runs migrations and points jobs at the files in their new folder.
        conn = db.get_conn()
        conn.execute("UPDATE exports SET status = 'expired' WHERE status = 'ready'")
        conn.execute(
            "UPDATE exports SET status = 'failed', error = 'Not finished when this backup was made' "
            "WHERE status = 'running'"
        )
        conn.commit()


def _int_header(request: Request, name: str) -> int | None:
    try:
        return int(request.headers[name])
    except (KeyError, ValueError):
        return None


@router.post("/admin/import", tags=["Admin"], summary="Restore a backup zip, replacing everything here")
async def import_backup(request: Request) -> dict[str, Any]:
    """
    Send the zip from /admin/export as the request body. Replaces this
    install's queue, users and uploads, so you log in again afterwards with
    the accounts from the backup. Admin only, or anyone before setup.
    """
    if users_db.count_users() > 0:
        auth.require_admin(request)
    Path(settings.DATA_DIR).mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=settings.DATA_DIR) as tmp:
        zip_path = Path(tmp) / "backup.zip"
        received = 0
        with open(zip_path, "wb") as out:
            async for chunk in request.stream():
                out.write(chunk)
                received += len(chunk)
        # The UI sends the file's size, which survives proxies that drop or
        # rewrite Content-Length, so a cut-off upload is caught here.
        expected = _int_header(request, "x-backup-size") or _int_header(request, "content-length")
        if expected and received < expected:
            raise _bad(f"The upload was cut off: {_mb(received)} of {_mb(expected)} arrived. "
                       "If you're restoring through the Home Assistant sidebar, try again on "
                       "port 8898 directly, e.g. http://homeassistant.local:8898.")
        staging = Path(tmp) / "staging"
        uploads = _extract(zip_path, staging)
        _swap_in(staging)
    jobs = db.get_conn().execute("SELECT COUNT(*) FROM jobs WHERE status != 'deleted'").fetchone()[0]
    return {"restored": True, "jobs": jobs, "files": uploads, "users": users_db.count_users()}
