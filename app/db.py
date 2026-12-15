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
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import settings

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None


def get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        Path(settings.DATA_DIR).mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(settings.DB_PATH, check_same_thread=False)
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
        _migrate_users(_conn)
    return _conn


def _migrate_users(conn: sqlite3.Connection) -> None:
    """
    Add the multi-user tables and jobs.owner_id. Safe to run on every boot,
    and from both add-on processes at once (they share the DB file).
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT    NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT    NOT NULL,
            is_admin      INTEGER NOT NULL DEFAULT 0,
            slicer_code   TEXT    NOT NULL UNIQUE,
            disabled      INTEGER NOT NULL DEFAULT 0,
            created_at    REAL    NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT    PRIMARY KEY,
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at REAL    NOT NULL,
            expires_at REAL    NOT NULL
        );
        CREATE TABLE IF NOT EXISTS api_tokens (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name         TEXT    NOT NULL,
            token_hash   TEXT    NOT NULL UNIQUE,
            created_at   REAL    NOT NULL,
            last_used_at REAL
        );
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    if "owner_id" not in cols:
        try:
            # NULL = not yet claimed. Existing jobs are claimed by the first
            # admin (see claim_unowned_jobs), which also runs on every boot.
            conn.execute("ALTER TABLE jobs ADD COLUMN owner_id INTEGER")
        except sqlite3.OperationalError:
            pass  # the other add-on process got there first
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_owner_status ON jobs(owner_id, status)")
    conn.commit()
    admin = conn.execute(
        "SELECT id FROM users WHERE is_admin = 1 ORDER BY id ASC LIMIT 1"
    ).fetchone()
    if admin:
        conn.execute("UPDATE jobs SET owner_id = ? WHERE owner_id IS NULL", (admin[0],))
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
    Set queue_position for queued jobs based on the supplied ID order.
    Only queued jobs are repositioned; non-queued IDs in the list are ignored.

    With owner_id (a regular user), only that user's queued jobs move, and only
    among the positions they already hold, so other users' jobs keep their
    place: A1 B1 A2 B2 reordered by A to [A2, A1] becomes A2 B1 A1 B2.

    Without owner_id (the admin), the listed jobs take positions 1.0, 2.0, ...
    """
    with _lock:
        conn = get_conn()
        if owner_id is None:
            queued_ids = {
                r[0] for r in conn.execute(
                    "SELECT id FROM jobs WHERE status = 'queued'"
                ).fetchall()
            }
            pos = 1.0
            for job_id in ordered_ids:
                if job_id in queued_ids:
                    conn.execute(
                        "UPDATE jobs SET queue_position = ? WHERE id = ?",
                        (pos, job_id),
                    )
                    pos += 1.0
        else:
            own = conn.execute(
                "SELECT id, queue_position FROM jobs "
                "WHERE status = 'queued' AND owner_id = ? "
                "ORDER BY queue_position ASC, id ASC",
                (owner_id,),
            ).fetchall()
            slots = [r["queue_position"] for r in own]
            own_ids = [r["id"] for r in own]
            listed = [i for i in dict.fromkeys(ordered_ids) if i in set(own_ids)]
            # Jobs missing from the list keep their relative order after the listed ones.
            new_order = listed + [i for i in own_ids if i not in set(listed)]
            # Slots can collide (two jobs at the same position); nudge them apart.
            for i in range(1, len(slots)):
                if slots[i] <= slots[i - 1]:
                    slots[i] = slots[i - 1] + 1e-6
            for job_id, pos in zip(new_order, slots):
                conn.execute(
                    "UPDATE jobs SET queue_position = ? WHERE id = ?", (pos, job_id)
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


def clear_queue(owner_id: int | None = None) -> int:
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

# ---------------------------------------------------------------------------
# Users, sessions, API tokens, settings
# ---------------------------------------------------------------------------

def _user_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["is_admin"] = bool(d.get("is_admin"))
    d["disabled"] = bool(d.get("disabled"))
    return d


def count_users() -> int:
    return get_conn().execute("SELECT COUNT(*) FROM users").fetchone()[0]


def create_user(username: str, password_hash: str, slicer_code: str, is_admin: bool) -> dict[str, Any]:
    """Insert a user. Raises sqlite3.IntegrityError if the username or code is taken."""
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, is_admin, slicer_code, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (username, password_hash, 1 if is_admin else 0, slicer_code, time.time()),
        )
        conn.commit()
        return get_user(cur.lastrowid)  # type: ignore[return-value,arg-type]


def get_user(user_id: int) -> dict[str, Any] | None:
    return _user_dict(get_conn().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())


def get_user_by_username(username: str) -> dict[str, Any] | None:
    return _user_dict(get_conn().execute(
        "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone())


def get_user_by_slicer_code(code: str) -> dict[str, Any] | None:
    return _user_dict(get_conn().execute(
        "SELECT * FROM users WHERE slicer_code = ?", (code,)
    ).fetchone())


def first_admin() -> dict[str, Any] | None:
    return _user_dict(get_conn().execute(
        "SELECT * FROM users WHERE is_admin = 1 AND disabled = 0 ORDER BY id ASC LIMIT 1"
    ).fetchone())


def list_users() -> list[dict[str, Any]]:
    conn = get_conn()
    rows = conn.execute(
        """SELECT users.*,
                  (SELECT COUNT(*) FROM jobs
                    WHERE jobs.owner_id = users.id AND jobs.status = 'queued') AS queued_count
             FROM users ORDER BY users.id ASC"""
    ).fetchall()
    return [_user_dict(r) for r in rows]  # type: ignore[misc]


def count_active_admins() -> int:
    return get_conn().execute(
        "SELECT COUNT(*) FROM users WHERE is_admin = 1 AND disabled = 0"
    ).fetchone()[0]


def update_user(user_id: int, **fields: Any) -> None:
    """Update any of: password_hash, is_admin, disabled, slicer_code."""
    allowed = {"password_hash", "is_admin", "disabled", "slicer_code"}
    sets = {k: v for k, v in fields.items() if k in allowed}
    if not sets:
        return
    for k in ("is_admin", "disabled"):
        if k in sets:
            sets[k] = 1 if sets[k] else 0
    with _lock:
        conn = get_conn()
        conn.execute(
            f"UPDATE users SET {', '.join(f'{k} = ?' for k in sets)} WHERE id = ?",
            (*sets.values(), user_id),
        )
        conn.commit()


def delete_user(user_id: int) -> None:
    """
    Remove a user, their sessions and tokens, and their unsent jobs.
    Sent jobs stay in the history, still pointing at the removed id, so they
    show as a deleted user and are never re-claimed by the admin.
    """
    with _lock:
        conn = get_conn()
        conn.execute(
            "UPDATE jobs SET status = 'deleted' "
            "WHERE owner_id = ? AND status IN ('queued', 'error')",
            (user_id,),
        )
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM api_tokens WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()


def claim_unowned_jobs(user_id: int) -> int:
    """Give every job with no owner (pre-users installs) to this user."""
    with _lock:
        conn = get_conn()
        cur = conn.execute("UPDATE jobs SET owner_id = ? WHERE owner_id IS NULL", (user_id,))
        conn.commit()
        return cur.rowcount


def create_session(token_hash: str, user_id: int, ttl_seconds: float) -> None:
    now = time.time()
    with _lock:
        conn = get_conn()
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token_hash, user_id, now, now + ttl_seconds),
        )
        conn.commit()


def get_session_user(token_hash: str) -> dict[str, Any] | None:
    row = get_conn().execute(
        "SELECT users.* FROM sessions JOIN users ON users.id = sessions.user_id "
        "WHERE sessions.token_hash = ? AND sessions.expires_at > ?",
        (token_hash, time.time()),
    ).fetchone()
    return _user_dict(row)


def delete_session(token_hash: str) -> None:
    with _lock:
        conn = get_conn()
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        conn.commit()


def delete_user_sessions(user_id: int, keep_token_hash: str | None = None) -> None:
    with _lock:
        conn = get_conn()
        conn.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash IS NOT ?",
            (user_id, keep_token_hash),
        )
        conn.commit()


def create_api_token(user_id: int, name: str, token_hash: str) -> dict[str, Any]:
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            "INSERT INTO api_tokens (user_id, name, token_hash, created_at) VALUES (?, ?, ?, ?)",
            (user_id, name, token_hash, time.time()),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, name, created_at, last_used_at FROM api_tokens WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
        return dict(row)


def list_api_tokens(user_id: int) -> list[dict[str, Any]]:
    rows = get_conn().execute(
        "SELECT id, name, created_at, last_used_at FROM api_tokens WHERE user_id = ? ORDER BY id ASC",
        (user_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def delete_api_token(user_id: int, token_id: int) -> bool:
    with _lock:
        conn = get_conn()
        cur = conn.execute(
            "DELETE FROM api_tokens WHERE id = ? AND user_id = ?", (token_id, user_id)
        )
        conn.commit()
        return cur.rowcount > 0


def get_api_token_user(token_hash: str) -> dict[str, Any] | None:
    conn = get_conn()
    row = conn.execute(
        "SELECT users.*, api_tokens.id AS token_id FROM api_tokens "
        "JOIN users ON users.id = api_tokens.user_id WHERE api_tokens.token_hash = ?",
        (token_hash,),
    ).fetchone()
    if row is None:
        return None
    with _lock:
        conn.execute(
            "UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (time.time(), row["token_id"])
        )
        conn.commit()
    user = _user_dict(row)
    user.pop("token_id", None)  # type: ignore[union-attr]
    return user


def get_setting(key: str, default: str | None = None) -> str | None:
    row = get_conn().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key: str, value: str | None) -> None:
    with _lock:
        conn = get_conn()
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()
