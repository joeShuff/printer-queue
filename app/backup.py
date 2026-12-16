"""
Backup and restore: the whole DATA_DIR (queue.db + uploads/) as one zip.

Export is how you move to another install, e.g. from the Docker image to the
Home Assistant add-on. Import replaces everything on this install with the
zip's contents. It works for an admin, or before setup while there are no
users yet, so a fresh install can be restored instead of set up.
"""
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from . import auth, db, users_db
from .config import settings

router = APIRouter()

DB_NAME = "queue.db"
UPLOADS = "uploads"


def _snapshot_db(dest: Path) -> None:
    """A consistent copy of the live database, even while it is in use."""
    with db._lock:
        target = sqlite3.connect(dest)
        try:
            db.get_conn().backup(target)
        finally:
            target.close()


def build_export(zip_path: Path) -> None:
    with tempfile.TemporaryDirectory(dir=settings.DATA_DIR) as tmp:
        snap = Path(tmp) / DB_NAME
        _snapshot_db(snap)
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(snap, DB_NAME)
            upload_dir = Path(settings.UPLOAD_DIR)
            if upload_dir.is_dir():
                for f in sorted(upload_dir.iterdir()):
                    if f.is_file():
                        # 3MFs are already zipped; storing them saves CPU on small hosts
                        zf.write(f, f"{UPLOADS}/{f.name}", compress_type=zipfile.ZIP_STORED)


@router.get("/admin/export", tags=["Admin"], summary="Download a backup zip of the queue, users and uploads")
async def export_backup(request: Request) -> FileResponse:
    auth.require_admin(request)
    fd, name = tempfile.mkstemp(suffix=".zip", dir=settings.DATA_DIR)
    os.close(fd)
    path = Path(name)
    try:
        build_export(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    stamp = time.strftime("%Y%m%d-%H%M")
    return FileResponse(
        path, media_type="application/zip", filename=f"printer-queue-backup-{stamp}.zip",
        background=BackgroundTask(path.unlink, missing_ok=True),
    )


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


def _extract(zip_path: Path, staging: Path) -> int:
    """Unpack a backup into staging/, checking every name. Returns the upload count."""
    try:
        zf = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        raise _bad("That file isn't a zip")
    with zf:
        names = [i for i in zf.infolist() if not i.is_dir()]
        if DB_NAME not in {i.filename for i in names}:
            raise _bad("That zip isn't a print queue backup: it has no queue.db")
        (staging / UPLOADS).mkdir(parents=True)
        uploads = 0
        for info in names:
            p = PurePosixPath(info.filename)
            if info.filename == DB_NAME:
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
        # Reopen now: runs migrations and points jobs at the files in their new folder.
        db.get_conn()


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
        with open(zip_path, "wb") as out:
            async for chunk in request.stream():
                out.write(chunk)
        staging = Path(tmp) / "staging"
        uploads = _extract(zip_path, staging)
        _swap_in(staging)
    jobs = db.get_conn().execute("SELECT COUNT(*) FROM jobs WHERE status != 'deleted'").fetchone()[0]
    return {"restored": True, "jobs": jobs, "files": uploads, "users": users_db.count_users()}
