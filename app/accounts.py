"""
Login, first-run setup, self-service account endpoints and the admin API.
"""
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import access, auth, notify, users_db
from .auth import current_user, require_admin

router = APIRouter()


class Credentials(BaseModel):
    username: str = Field(..., example="joe")
    password: str = Field(..., example="correct horse battery staple")


class PasswordChange(BaseModel):
    current_password: str
    new_password: str


class TokenCreate(BaseModel):
    name: str = Field(..., example="Home Assistant")


class SettingsUpdate(BaseModel):
    allow_signups: bool | None = None
    admins_see_other_prints: bool | None = None
    notify_camera: str | None = Field(None, example="camera.printer",
                                      description="Home Assistant camera whose picture goes with notifications; empty for none")


class NotifyEvents(BaseModel):
    events: list[str] = Field(..., example=["finished", "problem"],
                              description="Replaces your choice (see /auth/notifications)")


class UserUpdate(BaseModel):
    is_admin: bool | None = None
    disabled: bool | None = None
    password: str | None = None
    permissions: list[str] | None = Field(None, example=["clear_bed", "change_filament"],
                                          description="Replaces the user's granted permissions (see /admin/permissions)")
    upload_limit: int | None = Field(None, ge=-1, example=3,
                                     description="Most jobs they can have queued at once; -1 is unlimited. Admins have no limit.")
    notify_targets: list[str] | None = Field(None, example=["notify.joe_devices"],
                                             description="Home Assistant notify actions their notifications go to (see /admin/notifications)")


def signups_allowed() -> bool:
    return users_db.get_setting("allow_signups", "false") == "true"


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _set_session_cookie(request: Request, response: Response, user_id: int) -> None:
    token = auth.new_session(user_id)
    https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    )
    # Path "/" rather than the ingress root_path: in the add-on the UI is
    # also reachable directly on port 8898, where that prefix isn't used.
    response.set_cookie(
        auth.SESSION_COOKIE, token,
        max_age=auth.SESSION_TTL, httponly=True, samesite="lax", secure=https, path="/",
    )


def _me(user: dict[str, Any]) -> dict[str, Any]:
    return {
        **auth.public_user(user),
        "slicer_code": user["slicer_code"],
        "can": access.capabilities(user),
    }


# ---------------------------------------------------------------------------
# Login and setup
# ---------------------------------------------------------------------------

@router.get("/auth/state", tags=["Auth"], summary="What the UI should show: setup, login or the app")
async def auth_state(request: Request) -> dict[str, Any]:
    user = request.state.user
    return {
        "needs_setup": users_db.count_users() == 0,
        "allow_signups": signups_allowed(),
        "user": _me(user) if user else None,
    }


@router.post("/auth/setup", tags=["Auth"], summary="Create the first admin account")
async def setup(body: Credentials, request: Request, response: Response) -> dict[str, Any]:
    """
    Only works while there are no users. Every existing job (from before
    users were added) is given to this admin.
    """
    user = auth.create_first_admin(body.username, body.password)
    if user is None:
        raise HTTPException(status_code=409, detail="Setup is already done")
    _set_session_cookie(request, response, user["id"])
    return {"user": _me(user)}


@router.post("/auth/login", tags=["Auth"], summary="Log in")
async def login(body: Credentials, request: Request, response: Response) -> dict[str, Any]:
    ip = _client_ip(request)
    auth.check_rate_limit(ip)
    user = auth.authenticate(body.username, body.password)
    if user is None:
        auth.record_failure(ip)
        raise HTTPException(status_code=401, detail="Wrong username or password")
    auth.clear_failures(ip)
    _set_session_cookie(request, response, user["id"])
    return {"user": _me(user)}


@router.post("/auth/logout", tags=["Auth"], summary="Log out")
async def logout(request: Request, response: Response) -> dict[str, Any]:
    token = request.cookies.get(auth.SESSION_COOKIE)
    if token:
        auth.end_session(token)
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    return {"logged_out": True}


@router.post("/auth/register", tags=["Auth"], summary="Create an account (when signups are allowed)")
async def register(body: Credentials, request: Request, response: Response) -> dict[str, Any]:
    if users_db.count_users() == 0:
        raise HTTPException(status_code=409, detail="Create the admin account first")
    if not signups_allowed():
        raise HTTPException(status_code=403, detail="Signups are turned off")
    auth.check_rate_limit(_client_ip(request))
    user = auth.create_user(body.username, body.password, is_admin=False)
    _set_session_cookie(request, response, user["id"])
    return {"user": _me(user)}


# ---------------------------------------------------------------------------
# Your account
# ---------------------------------------------------------------------------

@router.get("/auth/me", tags=["Auth"], summary="The logged-in user")
async def me(user: dict = Depends(current_user)) -> dict[str, Any]:
    return _me(user)


@router.post("/auth/password", tags=["Auth"], summary="Change your password")
async def change_password(body: PasswordChange, request: Request, user: dict = Depends(current_user)) -> dict[str, Any]:
    if not auth.verify_password(body.current_password, user["password_hash"]):
        raise HTTPException(status_code=400, detail="Current password is wrong")
    auth.validate_password(body.new_password)
    users_db.update_user(user["id"], password_hash=auth.hash_password(body.new_password))
    # Log out every other browser.
    token = request.cookies.get(auth.SESSION_COOKIE)
    users_db.delete_user_sessions(user["id"], keep_token_hash=auth.session_hash(token) if token else None)
    return {"changed": True}


@router.post("/auth/slicer-code", tags=["Auth"], summary="Generate a new slicer check code")
async def regenerate_slicer_code(user: dict = Depends(current_user)) -> dict[str, Any]:
    """The old code stops working, so update OrcaSlicer afterwards."""
    code = auth.new_slicer_code()
    users_db.update_user(user["id"], slicer_code=code)
    return {"slicer_code": code}


@router.get("/auth/notifications", tags=["Auth"], summary="Your print notifications")
async def get_notifications(user: dict = Depends(current_user)) -> dict[str, Any]:
    """An admin picks the targets; you pick the events."""
    return {
        "targets": user["notify_targets"],
        "events": [{"name": k, "description": v, "on": k in user["notify_events"]} for k, v in notify.EVENTS.items()],
    }


@router.put("/auth/notifications", tags=["Auth"], summary="Choose which events you're notified about")
async def put_notifications(body: NotifyEvents, user: dict = Depends(current_user)) -> dict[str, Any]:
    users_db.update_user(user["id"], notify_events=notify.clean_events(body.events))
    return await get_notifications(users_db.get_user(user["id"]))  # type: ignore[arg-type]


@router.get("/auth/tokens", tags=["Auth"], summary="List your API tokens")
async def list_tokens(user: dict = Depends(current_user)) -> dict[str, Any]:
    return {"tokens": users_db.list_api_tokens(user["id"])}


@router.post("/auth/tokens", tags=["Auth"], summary="Create an API token")
async def create_token(body: TokenCreate, user: dict = Depends(current_user)) -> dict[str, Any]:
    """
    The token is shown once. Send it as `Authorization: Bearer <token>`.
    It acts as you, so an admin's token can call admin endpoints like
    `/queue/next`.
    """
    name = body.name.strip()[:64]
    if not name:
        raise HTTPException(status_code=422, detail="Give the token a name")
    token, record = auth.new_api_token(user["id"], name)
    return {"token": token, **record}


@router.delete("/auth/tokens/{token_id}", tags=["Auth"], summary="Revoke an API token")
async def delete_token(token_id: int, user: dict = Depends(current_user)) -> dict[str, Any]:
    if not users_db.delete_api_token(user["id"], token_id):
        raise HTTPException(status_code=404, detail="Token not found")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------

@router.get("/admin/settings", tags=["Admin"], summary="Server settings")
async def get_settings(_admin: dict = Depends(require_admin)) -> dict[str, Any]:
    return _settings()


def _settings() -> dict[str, Any]:
    return {
        "allow_signups": signups_allowed(),
        "admins_see_other_prints": access.admins_see_other_prints(),
        "notify_camera": users_db.get_setting(notify.CAMERA, ""),
    }


@router.put("/admin/settings", tags=["Admin"], summary="Change server settings")
async def put_settings(body: SettingsUpdate, _admin: dict = Depends(require_admin)) -> dict[str, Any]:
    if body.allow_signups is not None:
        users_db.set_setting("allow_signups", "true" if body.allow_signups else "false")
    if body.admins_see_other_prints is not None:
        users_db.set_setting(access.ADMINS_SEE_OTHER_PRINTS, "true" if body.admins_see_other_prints else "false")
    if body.notify_camera is not None:
        users_db.set_setting(notify.CAMERA, notify.clean_camera(body.notify_camera))
    return _settings()


@router.get("/admin/users", tags=["Admin"], summary="List users")
async def list_users(_admin: dict = Depends(require_admin)) -> dict[str, Any]:
    return {
        "users": [
            {**auth.public_user(u), "queued_count": u["queued_count"]}
            for u in users_db.list_users()
        ]
    }


def _would_remove_last_admin(target: dict[str, Any]) -> bool:
    return target["is_admin"] and not target["disabled"] and users_db.count_active_admins() <= 1


@router.get("/admin/permissions", tags=["Admin"], summary="Permissions an admin can grant a user")
async def list_permissions(_admin: dict = Depends(require_admin)) -> dict[str, Any]:
    """Admins have all of these. Grant them to a user with PATCH /admin/users/{id}."""
    return {"permissions": [{"name": k, "description": v} for k, v in access.PERMISSIONS.items()]}


@router.patch("/admin/users/{user_id}", tags=["Admin"], summary="Change a user's role, status, permissions or password")
async def update_user(user_id: int, body: UserUpdate, admin: dict = Depends(require_admin)) -> dict[str, Any]:
    target = users_db.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    changes: dict[str, Any] = {}
    if body.is_admin is not None and body.is_admin != target["is_admin"]:
        if not body.is_admin and _would_remove_last_admin(target):
            raise HTTPException(status_code=409, detail="There must be at least one admin")
        changes["is_admin"] = body.is_admin
    if body.disabled is not None and body.disabled != target["disabled"]:
        if body.disabled and target["id"] == admin["id"]:
            raise HTTPException(status_code=409, detail="You can't disable your own account")
        if body.disabled and _would_remove_last_admin(target):
            raise HTTPException(status_code=409, detail="There must be at least one admin")
        changes["disabled"] = body.disabled
    if body.permissions is not None:
        changes["permissions"] = access.clean_permissions(body.permissions)
    if body.upload_limit is not None:
        changes["upload_limit"] = body.upload_limit
    if body.notify_targets is not None:
        changes["notify_targets"] = notify.clean_targets(body.notify_targets)
    if body.password is not None:
        auth.validate_password(body.password)
        changes["password_hash"] = auth.hash_password(body.password)
    users_db.update_user(user_id, **changes)
    if changes.get("disabled") or "password_hash" in changes:
        users_db.delete_user_sessions(user_id)
    return {"user": auth.public_user(users_db.get_user(user_id))}  # type: ignore[arg-type]


@router.get("/admin/notifications", tags=["Admin"], summary="Home Assistant notify actions and cameras to choose from")
async def notification_options(_admin: dict = Depends(require_admin)) -> dict[str, Any]:
    """`available` is false, with the reason in `error`, if Home Assistant can't be used."""
    return await notify.options()


@router.post("/admin/users/{user_id}/notify-test", tags=["Admin"], summary="Send a test notification to a user's targets")
async def test_notification(user_id: int, _admin: dict = Depends(require_admin)) -> dict[str, Any]:
    target = users_db.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if not target["notify_targets"]:
        raise HTTPException(status_code=409, detail="Choose where their notifications go first")
    failed = await notify.send(target["notify_targets"], "Print queue test",
                               f"{target['username']}'s print notifications will arrive here.")
    if failed:
        raise HTTPException(status_code=502, detail="; ".join(f"{t}: {why}" for t, why in failed.items()))
    return {"sent": target["notify_targets"]}


@router.delete("/admin/users/{user_id}", tags=["Admin"], summary="Delete a user")
async def delete_user(user_id: int, admin: dict = Depends(require_admin)) -> dict[str, Any]:
    """Their queued jobs are removed; jobs already sent stay in the history."""
    target = users_db.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target["id"] == admin["id"]:
        raise HTTPException(status_code=409, detail="You can't delete your own account")
    if _would_remove_last_admin(target):
        raise HTTPException(status_code=409, detail="There must be at least one admin")
    users_db.delete_user(user_id)
    return {"deleted": True}
