"""
Who may do what. Every permission rule lives here, so endpoints make one
call instead of re-deriving the rules.

- Users see and act on their own jobs; admins on every job.
- One shared print order: a regular user may only send a job that is next.
- The print on the bed belongs to whoever owns the job we last dispatched,
  if its filename still matches. Anyone else (and everyone, for a print
  started on the printer itself) is not its owner: they can't see its name
  or thumbnail, watch the camera, switch the light, or pause/cancel it.
  Admins own every print.
- Admins can grant a regular user extra printer powers (PERMISSIONS). Admins
  have all of them.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from . import db, printer_link, users_db
from .config import settings


# -- Grantable permissions ----------------------------------------------------

CLEAR_BED = "clear_bed"
CONTROL_PRINTS = "control_prints"
SET_TEMPERATURE = "set_temperature"
CHANGE_FILAMENT = "change_filament"
JUMP_QUEUE = "jump_queue"
SEE_OTHER_PRINTS = "see_other_prints"
VIEW_CAMERA = "view_camera"
LIGHT = "light"

# What an admin can grant a regular user, in the order the admin UI lists them.
PERMISSIONS: dict[str, str] = {
    CLEAR_BED:       "Mark the bed as cleared after anyone's print",
    CONTROL_PRINTS:  "Pause, resume or cancel anyone's print",
    SEE_OTHER_PRINTS: "See the name, picture and owner of anyone's print",
    VIEW_CAMERA:     "Watch the camera during anyone's print",
    LIGHT:           "Switch the light during anyone's print",
    SET_TEMPERATURE: "Set bed and nozzle temperatures",
    CHANGE_FILAMENT: "Change IFS filament (set slots, load and unload)",
    JUMP_QUEUE:      "Send their own jobs ahead of other people's",
}


def clean_permissions(perms: Any) -> list[str]:
    """Known permission names only, in PERMISSIONS order. Raises 422 on an unknown one."""
    perms = set(perms or [])
    unknown = perms - PERMISSIONS.keys()
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown permission: {', '.join(sorted(unknown))}")
    return [p for p in PERMISSIONS if p in perms]


@dataclass(frozen=True)
class Who:
    """Someone acting on the queue: a logged-in user or a slicer code.

    id is None only for the printer's own check code before the admin
    account exists; those uploads are claimed when it's created.
    """
    id: int | None
    is_admin: bool
    permissions: frozenset[str] = frozenset()
    upload_limit: int = -1  # most queued jobs at once; -1 is unlimited


    def may(self, permission: str) -> bool:
        return self.is_admin or permission in self.permissions


def who(user: dict[str, Any]) -> Who:
    return Who(user["id"], user["is_admin"], frozenset(user.get("permissions") or ()),
               user.get("upload_limit", -1))


def has(user: dict[str, Any], permission: str) -> bool:
    """True if this user is an admin or was granted the permission."""
    return who(user).may(permission)


def require(user: dict[str, Any], permission: str) -> None:
    if not has(user, permission):
        raise HTTPException(status_code=403, detail="You don't have permission to do that")


def capabilities(user: dict[str, Any]) -> dict[str, bool]:
    """What the UI should offer this user. The server enforces the same rules."""
    admin = user["is_admin"]
    return {
        "see_all_jobs": admin,
        "send_next": admin,
        "purge": admin,
        "manage_users": admin,
        **{p: has(user, p) for p in PERMISSIONS},
    }


# -- Jobs ---------------------------------------------------------------------

def queue_scope(user: dict[str, Any]) -> int | None:
    """The owner_id to filter jobs by: None (everyone's) for admins."""
    return None if user["is_admin"] else user["id"]


def owned_job(job_id: int, user: dict[str, Any]) -> dict[str, Any]:
    """The job, if this user may act on it. Someone else's job is a 404, so ids don't leak."""
    job = db.get_job(job_id)
    if not job or (not user["is_admin"] and job.get("owner_id") != user["id"]):
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def may_jump_queue(user: dict[str, Any]) -> bool:
    return has(user, JUMP_QUEUE)


def upload_limit_reached(w: Who) -> bool:
    """True if this user already has as many queued jobs as an admin allows them."""
    if w.is_admin or w.id is None or w.upload_limit < 0:
        return False
    return len(db.list_jobs(status="queued", owner_id=w.id)) >= w.upload_limit


def is_next_in_line(job_id: int) -> bool:
    """True if sending this job now wouldn't skip anyone's queued job."""
    nxt = db.next_queued_job()
    return nxt is None or nxt["id"] == job_id


# -- Slicer codes -------------------------------------------------------------

def slicer_identity(serial: str, check_code: str) -> Who | None:
    """
    Who OrcaSlicer is connecting as. A user's personal code maps to them.
    The printer's real check code maps to the admin, so slicer profiles from
    before users existed keep working.
    """
    if serial != settings.PRINTER_SERIAL or not check_code:
        return None
    if check_code == settings.PRINTER_CHECK_CODE:
        admin = users_db.first_admin()
        return Who(admin["id"] if admin else None, True)
    user = users_db.get_user_by_slicer_code(check_code)
    if user is None or user["disabled"]:
        return None
    return who(user)


# -- The print on the bed -----------------------------------------------------

def _strip_ext(name: str) -> str:
    name = Path(name or "").name.lower()
    for ext in (".3mf", ".gcode", ".gx", ".g"):
        name = name.removesuffix(ext)
    return name


def current_print_job(detail: dict) -> dict[str, Any] | None:
    """The queue job on the printer now, if we can tell (see module docstring)."""
    file_name = detail.get("printFileName") or ""
    job_id = users_db.get_setting("current_job_id")
    if not file_name or not job_id:
        return None
    job = db.get_job(int(job_id))
    if job and _strip_ext(job["filename"]) == _strip_ext(file_name):
        return job
    return None


def owns_current_print(w: Who, detail: dict) -> bool:
    if w.is_admin:
        return True
    job = current_print_job(detail)
    return bool(job and w.id is not None and job.get("owner_id") == w.id)


async def owns_print_now(w: Who) -> bool:
    """owns_current_print against the printer's live state."""
    return w.is_admin or owns_current_print(w, await printer_link.detail())


def may_see_print(w: Who, detail: dict) -> bool:
    """See the name, thumbnail and owner of the print on the bed."""
    return w.may(SEE_OTHER_PRINTS) or owns_current_print(w, detail)


def may_view_camera(w: Who, detail: dict) -> bool:
    """Watch the camera: during your own print, or with view_camera."""
    return w.may(VIEW_CAMERA) or owns_current_print(w, detail)


def may_switch_light(w: Who, detail: dict) -> bool:
    """Switch the light: during your own print, or with light."""
    return w.may(LIGHT) or owns_current_print(w, detail)


async def require_see_print(user: dict[str, Any]) -> None:
    w = who(user)
    if not (w.may(SEE_OTHER_PRINTS) or await owns_print_now(w)):
        raise HTTPException(status_code=403, detail="You don't have permission to see this print")


async def require_camera(user: dict[str, Any]) -> None:
    w = who(user)
    if not (w.may(VIEW_CAMERA) or await owns_print_now(w)):
        raise HTTPException(status_code=403, detail="The camera is only available during your own prints")


LIGHT_COMMAND = "lightControl_cmd"
JOB_COMMAND = "jobCtl_cmd"
CLEAR_BED_COMMAND = ("stateCtrl_cmd", "setClearPlatform")


def is_clear_bed(cmd: str, args: dict | None) -> bool:
    return (cmd, (args or {}).get("action")) == CLEAR_BED_COMMAND


async def may_clear_bed(w: Who) -> bool:
    """Confirm the bed is empty: the last print's owner, admins, and anyone granted clear_bed."""
    return w.may(CLEAR_BED) or await owns_print_now(w)


def may_control_print(w: Who, detail: dict) -> bool:
    """Pause, resume or cancel the print on the bed."""
    return w.may(CONTROL_PRINTS) or owns_current_print(w, detail)


async def may_send_command(w: Who, cmd: str, args: dict | None = None) -> bool:
    """
    The light, clearing the bed and pause/resume/cancel are for the print's
    owner, admins, and users granted that permission. Any other raw command
    is for the print's owner or an admin.
    """
    if cmd == LIGHT_COMMAND and w.may(LIGHT):
        return True
    if is_clear_bed(cmd, args):
        return await may_clear_bed(w)
    if cmd == JOB_COMMAND and w.may(CONTROL_PRINTS):
        return True
    return await owns_print_now(w)
