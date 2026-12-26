"""
Users, passwords, sessions and API tokens.

- Passwords: stdlib scrypt with a random salt, stored as
  scrypt$n$r$p$salt_hex$hash_hex.
- Browser sessions: a random token in the `pq_session` cookie. The DB only
  keeps its SHA-256, so a leaked DB can't be replayed as a login.
- API tokens: `Authorization: Bearer <token>`, for Home Assistant automations
  and scripts. Also stored as SHA-256.
- Slicer codes: each user's personal FlashForge "check code" for OrcaSlicer,
  which is how an upload is tied to its owner.
"""
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import access, users_db
from .config import settings

SESSION_COOKIE = "pq_session"
SESSION_TTL = 30 * 24 * 3600  # 30 days

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
MIN_PASSWORD = 8


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_hex, hash_hex = stored.split("$")
        if algo != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=bytes.fromhex(salt_hex), n=int(n), r=int(r), p=int(p)
        )
        return hmac.compare_digest(digest.hex(), hash_hex)
    except (ValueError, TypeError):
        return False


# A hash to check against when the username doesn't exist, so a login for an
# unknown user takes as long as one with a wrong password.
_DUMMY_HASH = hash_password(secrets.token_hex(8))


def validate_credentials(username: str, password: str) -> None:
    if not USERNAME_RE.match(username or ""):
        raise HTTPException(
            status_code=422,
            detail="Username must be 3–32 characters: letters, numbers, dot, dash or underscore",
        )
    validate_password(password)


def validate_password(password: str) -> None:
    if len(password or "") < MIN_PASSWORD:
        raise HTTPException(status_code=422, detail=f"Password must be at least {MIN_PASSWORD} characters")


def authenticate(username: str, password: str) -> dict[str, Any] | None:
    user = users_db.get_user_by_username(username or "")
    if user is None:
        verify_password(password or "", _DUMMY_HASH)
        return None
    if not verify_password(password or "", user["password_hash"]):
        return None
    if user["disabled"]:
        return None
    return user


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------

def _sha256(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    users_db.create_session(_sha256(token), user_id, SESSION_TTL)
    return token


def end_session(token: str) -> None:
    users_db.delete_session(_sha256(token))


def session_hash(token: str) -> str:
    return _sha256(token)


def new_api_token(user_id: int, name: str) -> tuple[str, dict[str, Any]]:
    token = "pq_" + secrets.token_urlsafe(32)
    return token, users_db.create_api_token(user_id, name, _sha256(token))


def new_slicer_code() -> str:
    """An 8-digit code, like the printer's own check code, unique across users."""
    while True:
        code = f"{secrets.randbelow(10**8):08d}"
        if code != settings.PRINTER_CHECK_CODE and users_db.get_user_by_slicer_code(code) is None:
            return code


def create_first_admin(username: str, password: str) -> dict[str, Any] | None:
    """The first admin, claiming every existing job. None if setup was already done."""
    validate_credentials(username, password)
    return users_db.create_first_admin(username, hash_password(password), new_slicer_code())


def create_user(username: str, password: str, is_admin: bool) -> dict[str, Any]:
    validate_credentials(username, password)
    for _ in range(5):
        try:
            return users_db.create_user(username, hash_password(password), new_slicer_code(), is_admin)
        except sqlite3.IntegrityError:
            if users_db.get_user_by_username(username):
                raise HTTPException(status_code=409, detail="That username is taken")
            # slicer code collided with a concurrent signup; try another
    raise HTTPException(status_code=500, detail="Could not create user")


# ---------------------------------------------------------------------------
# Request identity
# ---------------------------------------------------------------------------

# Paths that work without a login. The FlashForge protocol endpoints use
# the slicer check code instead (see access.slicer_identity), and the UI page
# itself shows the login screen.
SLICER_PATHS = {"/product", "/detail", "/control", "/gcodeList", "/gcodeThumb", "/uploadGcode"}
PUBLIC_PATHS = {
    "/", "/health",
    "/auth/state", "/auth/login", "/auth/logout", "/auth/setup", "/auth/register",
    "/admin/import",  # checks for itself: an admin, or anyone before setup
} | SLICER_PATHS

# Camera viewers like VLC can't send headers, so this path also takes an
# API token as ?token=. Nowhere else, to keep tokens out of URLs and logs.
QUERY_TOKEN_PATHS = {"/printer/stream"}


def route_path(request: Request) -> str:
    """The path as the app's routes see it, without the HA ingress prefix."""
    root = request.scope.get("root_path") or ""
    path = request.scope["path"]
    return (path.removeprefix(root) or "/") if root else path


def user_from_request(request: Request) -> dict[str, Any] | None:
    """The logged-in, enabled user: from a Bearer token, ?token= where allowed, or the session cookie."""
    header = request.headers.get("authorization", "")
    query_token = request.query_params.get("token") if route_path(request) in QUERY_TOKEN_PATHS else None
    if header.lower().startswith("bearer "):
        user = users_db.get_api_token_user(_sha256(header[7:].strip()))
    elif query_token:
        user = users_db.get_api_token_user(_sha256(query_token))
    else:
        token = request.cookies.get(SESSION_COOKIE)
        user = users_db.get_session_user(_sha256(token)) if token else None
    if user is None or user["disabled"]:
        return None
    return user


async def require_login(request: Request, call_next):
    """HTTP middleware: sets request.state.user, and 401s non-public paths without one."""
    request.state.user = user_from_request(request)
    if request.state.user is None and route_path(request) not in PUBLIC_PATHS:
        return JSONResponse({"detail": "Not logged in"}, status_code=401)
    return await call_next(request)


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    """The fields of a user that are safe to send to the browser."""
    return {
        "id": user["id"],
        "username": user["username"],
        "is_admin": user["is_admin"],
        "permissions": list(user.get("permissions") or []),
        "upload_limit": user.get("upload_limit", -1),
        "notify_targets": list(user.get("notify_targets") or []),
        "notify_events": list(user.get("notify_events") or []),
        "disabled": user["disabled"],
        "created_at": user["created_at"],
    }


def current_user(request: Request) -> dict[str, Any]:
    """FastAPI dependency: the logged-in user (the auth middleware already checked)."""
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(status_code=401, detail="Not logged in")
    return user


def require_admin(request: Request) -> dict[str, Any]:
    user = current_user(request)
    if not user["is_admin"]:
        raise HTTPException(status_code=403, detail="Admin only")
    return user


def require_permission(permission: str):
    """FastAPI dependency: the user, if they're an admin or were granted this permission."""
    def dep(request: Request) -> dict[str, Any]:
        user = current_user(request)
        access.require(user, permission)
        return user
    return dep


# ---------------------------------------------------------------------------
# Login rate limit (in memory, per process, per client IP)
# ---------------------------------------------------------------------------

_LOGIN_WINDOW = 300
_LOGIN_MAX_FAILURES = 10
_failures: dict[str, deque] = defaultdict(deque)


def _prune(ip: str, now: float) -> deque:
    q = _failures[ip]
    while q and q[0] < now - _LOGIN_WINDOW:
        q.popleft()
    return q


def check_rate_limit(ip: str) -> None:
    if len(_prune(ip, time.time())) >= _LOGIN_MAX_FAILURES:
        raise HTTPException(status_code=429, detail="Too many failed logins. Try again in a few minutes.")


def record_failure(ip: str) -> None:
    _prune(ip, time.time()).append(time.time())


def clear_failures(ip: str) -> None:
    _failures.pop(ip, None)
