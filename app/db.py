"""
SQLite-backed queue store.

Each job stores:
  - Raw request headers + body path for byte-for-byte replay to the printer
  - UI metadata: filename, file size, material mappings, tool count, estimated
    print time, leveling flag — everything needed to build a queue UI
  - queue_position (REAL): explicit ordering for queued jobs. Float so we can
    insert between items cheaply. Sorted ascending; lowest = next to print.
"""
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import settings

_lock = threading.RLock()  # re-entrant: get_conn() can migrate while a caller holds it
_conn: sqlite3.Connection | None = None
_conn_inode: int | None = None  # which file _conn has open


def _db_inode() -> int | None:
    try:
        return os.stat(settings.DB_PATH).st_ino
    except OSError:
        return None


def get_conn() -> sqlite3.Connection:
    global _conn, _conn_inode
    if _conn is not None and _db_inode() != _conn_inode:
        # A backup import (maybe in the add-on's other server process) swapped
        # the database file. Reopen so we don't keep using the old one.
        with _lock:
            if _conn is not None and _db_inode() != _conn_inode:
                _conn.close()
                _conn = None
    if _conn is None:
        Path(settings.DATA_DIR).mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(settings.DB_PATH, check_same_thread=False)
        _conn_inode = _db_inode()
        _conn.row_factory = sqlite3.Row
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                status          TEXT    NOT NULL DEFAULT 'queued',
                created_at      REAL    NOT NULL,
                sent_at         REAL,
                error           TEXT,

                queue_position  REAL    NOT NULL DEFAULT 0,

                raw_headers     TEXT    NOT NULL,
                body_path       TEXT    NOT NULL,
                gcode_path      TEXT,

                filename        TEXT    NOT NULL,
                file_size       INTEGER NOT NULL DEFAULT 0,
                tool_count      INTEGER NOT NULL DEFAULT 1,
                use_matl_station INTEGER NOT NULL DEFAULT 0,
                leveling_before_print INTEGER NOT NULL DEFAULT 0,
                printing_time   INTEGER NOT NULL DEFAULT 0,
                total_layers    INTEGER NOT NULL DEFAULT 0,
                material_mappings TEXT,
                content_type    TEXT    NOT NULL DEFAULT ''
            )
            """
        )
        _conn.commit()
        # Migration: add queue_position to existing DBs
        cols = {r[1] for r in _conn.execute("PRAGMA table_info(jobs)")}
        if "queue_position" not in cols:
            _conn.execute("ALTER TABLE jobs ADD COLUMN queue_position REAL NOT NULL DEFAULT 0")
            # Assign positions based on existing id order
            rows = _conn.execute(
                "SELECT id FROM jobs WHERE status = 'queued' ORDER BY id ASC"
            ).fetchall()
            for i, row in enumerate(rows):
                _conn.execute(
                    "UPDATE jobs SET queue_position = ? WHERE id = ?",
                    (float(i + 1), row[0]),
                )
            _conn.commit()
        from . import users_db  # the user tables build on jobs
        users_db.migrate(_conn)
        from . import backup
        backup.migrate(_conn)
        _rebase_upload_paths(_conn)
    return _conn


def _rebase_upload_paths(conn: sqlite3.Connection) -> None:
    """Point stored file paths at the current UPLOAD_DIR.

    Jobs store absolute paths, so a DATA_DIR copied to a new place (Docker's
    /data to the HA add-on's /share/printer-queue) would leave every job
    pointing at files that are not there. Files always live directly in
    UPLOAD_DIR, so keep each file name and swap the folder.
    """
    upload_dir = Path(settings.UPLOAD_DIR)
    rows = conn.execute("SELECT id, body_path, gcode_path FROM jobs").fetchall()
    changed = 0
    for r in rows:
        new = {}
        for col in ("body_path", "gcode_path"):
            old = r[col]
            if old and Path(old).parent != upload_dir:
                new[col] = str(upload_dir / Path(old).name)
        if new:
            sets = ", ".join(f"{c} = ?" for c in new)
            conn.execute(f"UPDATE jobs SET {sets} WHERE id = ?", (*new.values(), r["id"]))
            changed += 1
    if changed:
        conn.commit()


def _next_position(conn: sqlite3.Connection) -> float:
    """Return a position value one step after the current last queued job."""
    row = conn.execute(
        "SELECT MAX(queue_position) FROM jobs WHERE status = 'queued'"
    ).fetchone()
    current_max = row[0] if row[0] is not None else 0.0
    return current_max + 1.0


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for field in ("raw_headers", "material_mappings"):
        raw = d.get(field)
        if raw:
            try:
                d[field] = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                d[field] = None
    d["use_matl_station"] = bool(d.get("use_matl_station"))
    d["leveling_before_print"] = bool(d.get("leveling_before_print"))
    return d


def add_job(
    raw_headers: dict,
    body_path: str,
    content_type: str,
    filename: str,
    file_size: int,
    tool_count: int,
    use_matl_station: bool,
    leveling_before_print: bool,
    printing_time: int,
    total_layers: int,
    material_mappings: list,
    owner_id: int | None = None,
) -> dict[str, Any]:
    with _lock:
        conn = get_conn()
        pos = _next_position(conn)
        cur = conn.execute(
            """INSERT INTO jobs (
                status, created_at, queue_position,
                raw_headers, body_path, content_type,
                filename, file_size, tool_count,
                use_matl_station, leveling_before_print,
                printing_time, total_layers, material_mappings, owner_id
               ) VALUES ('queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                time.time(),
                pos,
                json.dumps(raw_headers),
                body_path,
                content_type,
                filename,
                file_size,
                tool_count,
                1 if use_matl_station else 0,
                1 if leveling_before_print else 0,
                printing_time,
                total_layers,
                json.dumps(material_mappings),
                owner_id,
            ),
        )
        conn.commit()
        return get_job(cur.lastrowid)  # type: ignore[arg-type]


def set_body_path(job_id: int, body_path: str) -> None:
    with _lock:
        conn = get_conn()
        conn.execute("UPDATE jobs SET body_path = ? WHERE id = ?", (body_path, job_id))
        conn.commit()


def set_gcode_path(job_id: int, gcode_path: str) -> None:
    with _lock:
        conn = get_conn()
        conn.execute("UPDATE jobs SET gcode_path = ? WHERE id = ?", (gcode_path, job_id))
        conn.commit()


def set_print_meta(job_id: int, printing_time: int, total_layers: int) -> None:
    with _lock:
        conn = get_conn()
        conn.execute(
            "UPDATE jobs SET printing_time = ?, total_layers = ? WHERE id = ?",
            (printing_time, total_layers, job_id),
        )
        conn.commit()


# Jobs joined with their owner's name. owner_username is NULL for unclaimed
# jobs and for jobs whose owner was deleted.
_JOB_SELECT = (
    "SELECT jobs.*, users.username AS owner_username "
    "FROM jobs LEFT JOIN users ON users.id = jobs.owner_id"
)


def get_job(job_id: int) -> dict[str, Any] | None:
    conn = get_conn()
    row = conn.execute(f"{_JOB_SELECT} WHERE jobs.id = ?", (job_id,)).fetchone()
    return _row_to_dict(row) if row else None


def list_jobs(
    status: str | None = None,
    include_deleted: bool = False,
    owner_id: int | None = None,
) -> list[dict[str, Any]]:
    """List jobs in queue order. owner_id limits the list to one user's jobs."""
    conn = get_conn()
    where: list[str] = []
    args: list[Any] = []
    if status:
        where.append("jobs.status = ?")
        args.append(status)
    elif not include_deleted:
        where.append("jobs.status != 'deleted'")
    if owner_id is not None:
        where.append("jobs.owner_id = ?")
        args.append(owner_id)
    sql = _JOB_SELECT
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY jobs.queue_position ASC, jobs.id ASC"
    return [_row_to_dict(r) for r in conn.execute(sql, args).fetchall()]


def next_queued_job() -> dict[str, Any] | None:
    """The job that prints next, whoever owns it."""
    conn = get_conn()
    row = conn.execute(
        f"{_JOB_SELECT} WHERE jobs.status = 'queued' "
        "ORDER BY jobs.queue_position ASC, jobs.id ASC LIMIT 1"
    ).fetchone()
    return _row_to_dict(row) if row else None


def reorder_queue(ordered_ids: list[int], owner_id: int | None = None) -> None:
    """
    Reorder queued jobs. The jobs in scope (one user's, or every queued job
    when owner_id is None) swap among the places they already hold, in the
    order given; jobs in scope but missing from the list keep their relative
    order after the listed ones. Jobs out of scope don't move.

    Example: A1 B1 A2 B2, user A orders [A2, A1] -> A2 B1 A1 B2.

    The whole queue is then renumbered 1.0, 2.0, ... so no two jobs share
    a position.
    """
    with _lock:
        conn = get_conn()
        queue = conn.execute(
            "SELECT id, owner_id FROM jobs WHERE status = 'queued' "
            "ORDER BY queue_position ASC, id ASC"
        ).fetchall()
        in_scope = [r["id"] for r in queue if owner_id is None or r["owner_id"] == owner_id]
        scope = set(in_scope)
        listed = [i for i in dict.fromkeys(ordered_ids) if i in scope]
        moved = iter(listed + [i for i in in_scope if i not in set(listed)])
        final = [next(moved) if r["id"] in scope else r["id"] for r in queue]
        conn.executemany(
            "UPDATE jobs SET queue_position = ? WHERE id = ?",
            [(float(pos), job_id) for pos, job_id in enumerate(final, start=1)],
        )
        conn.commit()


def set_status(job_id: int, status: str, error: str | None = None) -> None:
    with _lock:
        conn = get_conn()
        if status == "sent":
            conn.execute(
                "UPDATE jobs SET status = ?, sent_at = ?, error = ? WHERE id = ?",
                (status, time.time(), error, job_id),
            )
        else:
            conn.execute(
                "UPDATE jobs SET status = ?, error = ? WHERE id = ?",
                (status, error, job_id),
            )
        conn.commit()


def requeue_job(job_id: int) -> bool:
    """Reset any job back to queued at the end of the queue."""
    with _lock:
        conn = get_conn()
        pos = _next_position(conn)
        cur = conn.execute(
            "UPDATE jobs SET status = 'queued', sent_at = NULL, error = NULL, queue_position = ? WHERE id = ?",
            (pos, job_id),
        )
        conn.commit()
        return cur.rowcount > 0


def update_raw_headers(job_id: int, raw_headers: dict) -> None:
    with _lock:
        conn = get_conn()
        conn.execute(
            "UPDATE jobs SET raw_headers = ? WHERE id = ?",
            (json.dumps(raw_headers), job_id),
        )
        conn.commit()


def update_material_mappings(job_id: int, material_mappings: list) -> bool:
    """Update the material mappings for a queued job."""
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            "UPDATE jobs SET material_mappings = ? WHERE id = ? AND status = 'queued'",
            (json.dumps(material_mappings), job_id),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_job(job_id: int) -> bool:
    """Soft-delete a job."""
    with _lock:
        conn = get_conn()
        cur = conn.execute("UPDATE jobs SET status = 'deleted' WHERE id = ?", (job_id,))
        conn.commit()
        return cur.rowcount > 0


def clear_queue(owner_id: int | None) -> int:
    """Soft-delete queued/error jobs: one user's, or everyone's when owner_id is None."""
    with _lock:
        conn = get_conn()
        if owner_id is None:
            cur = conn.execute(
                "UPDATE jobs SET status = 'deleted' WHERE status IN ('queued', 'error')"
            )
        else:
            cur = conn.execute(
                "UPDATE jobs SET status = 'deleted' "
                "WHERE status IN ('queued', 'error') AND owner_id = ?",
                (owner_id,),
            )
        conn.commit()
        return cur.rowcount


def active_file_paths() -> set[str]:
    """Return all file paths (body + gcode) referenced by any non-deleted job."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT body_path, gcode_path FROM jobs WHERE status != 'deleted'"
    ).fetchall()
    paths = set()
    for r in rows:
        if r["body_path"]:
            paths.add(r["body_path"])
        if r["gcode_path"]:
            paths.add(r["gcode_path"])
    return paths


def hard_delete_deleted_jobs() -> int:
    """Permanently remove all soft-deleted rows."""
    with _lock:
        conn = get_conn()
        cur = conn.execute("DELETE FROM jobs WHERE status = 'deleted'")
        conn.commit()
        return cur.rowcount
