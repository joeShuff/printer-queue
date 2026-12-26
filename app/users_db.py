"""
Users, sessions, API tokens and server settings, in the same SQLite file as
the jobs (see db.py). Jobs point at their owner with jobs.owner_id.
"""
import sqlite3
import time
from typing import Any

from .db import _lock, get_conn


def migrate(conn: sqlite3.Connection) -> None:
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
            permissions   TEXT    NOT NULL DEFAULT '',
            upload_limit  INTEGER NOT NULL DEFAULT -1,
            notify_urls   TEXT    NOT NULL DEFAULT '',
            notify_events TEXT    NOT NULL DEFAULT 'finished',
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
    user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
    for col, ddl in (
        # Comma-separated names from access.PERMISSIONS, granted by an admin.
        ("permissions", "permissions TEXT NOT NULL DEFAULT ''"),
        # Most queued jobs a user may have at once; -1 is unlimited.
        ("upload_limit", "upload_limit INTEGER NOT NULL DEFAULT -1"),
        # The user's Apprise URLs, one per line, and the comma-separated names
        # from notify.EVENTS that they want to hear about.
        ("notify_urls", "notify_urls TEXT NOT NULL DEFAULT ''"),
        ("notify_events", "notify_events TEXT NOT NULL DEFAULT 'finished'"),
    ):
        if col not in user_cols:
            try:
                conn.execute(f"ALTER TABLE users ADD COLUMN {ddl}")
            except sqlite3.OperationalError:
                pass  # the other add-on process got there first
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
    # Jobs uploaded with the printer's own code before setup finished.
    admin = first_admin()
    if admin:
        claim_unowned_jobs(admin["id"])


# Columns that hold a list, and what separates its items. URLs can have commas.
_LIST_FIELDS = {"permissions": ",", "notify_events": ",", "notify_urls": "\n"}


def _user_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["is_admin"] = bool(d.get("is_admin"))
    d["disabled"] = bool(d.get("disabled"))
    for k, sep in _LIST_FIELDS.items():
        d[k] = [v for v in (d.get(k) or "").split(sep) if v]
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


def create_first_admin(username: str, password_hash: str, slicer_code: str) -> dict[str, Any] | None:
    """
    Create the admin and claim every unowned job, but only if there are no
    users yet. One write transaction, so two setups at once (or both add-on
    processes) can't both succeed. Returns None if setup was already done.
    """
    with _lock:
        conn = get_conn()
        conn.commit()  # make sure no implicit transaction is open
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
                conn.rollback()
                return None
            cur = conn.execute(
                "INSERT INTO users (username, password_hash, is_admin, slicer_code, created_at) "
                "VALUES (?, ?, 1, ?, ?)",
                (username, password_hash, slicer_code, time.time()),
            )
            conn.execute("UPDATE jobs SET owner_id = ? WHERE owner_id IS NULL", (cur.lastrowid,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return get_user(cur.lastrowid)  # type: ignore[arg-type]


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
    """Update any of: password_hash, is_admin, disabled, slicer_code, upload_limit, or a list for any of _LIST_FIELDS."""
    unknown = set(fields) - {"password_hash", "is_admin", "disabled", "slicer_code", "upload_limit", *_LIST_FIELDS}
    if unknown:
        raise ValueError(f"update_user: unknown fields {sorted(unknown)}")
    sets = dict(fields)
    if not sets:
        return
    for k in ("is_admin", "disabled"):
        if k in sets:
            sets[k] = 1 if sets[k] else 0
    for k, sep in _LIST_FIELDS.items():
        if k in sets:
            sets[k] = sep.join(sets[k])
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
    """
    Give every job with no owner to this admin: jobs from before users
    existed, and uploads made with the printer's own code before setup.
    """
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


_LAST_USED_EVERY = 300  # seconds; don't write on every request (the camera polls)


def get_api_token_user(token_hash: str) -> dict[str, Any] | None:
    conn = get_conn()
    row = conn.execute(
        "SELECT users.*, api_tokens.id AS token_id, api_tokens.last_used_at AS token_used "
        "FROM api_tokens JOIN users ON users.id = api_tokens.user_id "
        "WHERE api_tokens.token_hash = ?",
        (token_hash,),
    ).fetchone()
    if row is None:
        return None
    now = time.time()
    if not row["token_used"] or now - row["token_used"] > _LAST_USED_EVERY:
        with _lock:
            conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row["token_id"]))
            conn.commit()
    user = _user_dict(row)
    user.pop("token_id", None)  # type: ignore[union-attr]
    user.pop("token_used", None)  # type: ignore[union-attr]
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
