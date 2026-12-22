"""
Who may do what. Every permission rule lives here, so endpoints make one
call instead of re-deriving the rules.

- Users see and act on their own jobs; admins on every job.
- One shared print order: a regular user may only send a job that is next.
- The print on the bed belongs to whoever owns the job we last dispatched,
  if its filename still matches. Anyone else (and everyone, for a print
  started on the printer itself) is not its owner: they can't see its name
  or thumbnail, watch the camera, switch the light, or pause/cancel it.
  Admins own every print, but by default they don't see the name or
  picture of anyone else's print or queued job either (they still see its
  owner and can manage it). The admins_see_other_prints setting turns that
  off.
- Admins can grant a regular user extra printer powers (PERMISSIONS). Admins
  have all of them. Five of them (ON_YOUR_OWN_PRINT) are things everyone may
  already do with their own print; granting one extends it to anyone's.
"""
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import HTTPException

from . import db, printer_link, users_db
from .config import settings
from .threemf import tool_changes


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


# What the owner of the print on the bed may do with it without being granted
# anything. Granting one of these extends it to every print.
ON_YOUR_OWN_PRINT = frozenset({CLEAR_BED, CONTROL_PRINTS, SEE_OTHER_PRINTS, VIEW_CAMERA, LIGHT})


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
        """Granted this permission everywhere (admins have them all, see_other_prints only if the setting allows)."""
        if self.is_admin:
            return permission != SEE_OTHER_PRINTS or admins_see_other_prints()
        return permission in self.permissions


ADMINS_SEE_OTHER_PRINTS = "admins_see_other_prints"


def admins_see_other_prints() -> bool:
    """Whether admins see the names and pictures of other users' prints. Off by default."""
    return users_db.get_setting(ADMINS_SEE_OTHER_PRINTS, "false") == "true"


def who(user: dict[str, Any]) -> Who:
    return Who(user["id"], user["is_admin"], frozenset(user.get("permissions") or ()),
               user.get("upload_limit", -1))


def has(user: dict[str, Any], permission: str) -> bool:
    """True if this user is an admin or was granted the permission."""
    return who(user).may(permission)


FORBIDDEN = "You don't have permission to do that"


def require(user: dict[str, Any], permission: str) -> None:
    if not has(user, permission):
        raise HTTPException(status_code=403, detail=FORBIDDEN)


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


HIDDEN_PRINT_NAME = "Another user's print"


def sees_job(job: dict[str, Any], user: dict[str, Any]) -> bool:
    """Whether this user may see the job's name and picture."""
    return job.get("owner_id") == user["id"] or has(user, SEE_OTHER_PRINTS)


def present_job(job: dict[str, Any] | None, user: dict[str, Any]) -> dict[str, Any] | None:
    """
    The job as this user may see it. Someone else's job keeps its place,
    status, owner, timings and filament (so an admin can still manage it),
    but loses its name and anything that carries it (`hidden: true`).
    """
    if job is None:
        return None
    if sees_job(job, user):
        return {**job, "hidden": False}
    return {
        **job,
        "filename": HIDDEN_PRINT_NAME,
        "raw_headers": None,
        "body_path": None,
        "gcode_path": None,
        "hidden": True,
    }


def queue_full(w: Who) -> bool:
    """True if this user already has as many queued jobs as an admin allows them."""
    if w.is_admin or w.id is None or w.upload_limit < 0:
        return False
    return len(db.list_jobs(status="queued", owner_id=w.id)) >= w.upload_limit


def queue_full_message(w: Who) -> str:
    return f"Queue limit reached: you can have {w.upload_limit} jobs waiting at once"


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


# Printer states in which a print is under way (compared in lower case).
_PRINT_UNDER_WAY = {"printing", "heating", "calibrating", "calibrate_doing", "pausing", "pause", "paused"}


def current_slot(detail: dict) -> int | None:
    """
    The IFS slot feeding the printer, or None if we can't tell. The AD5X's own
    value can't be used during a print: it is often 1 until the first filament
    is loaded, and it doesn't follow colour changes. So during a print we
    sent, go by the slots the job is mapped to. May read the sliced file, so
    call it off the event loop.
    """
    reported = (detail.get("matlStationInfo") or {}).get("currentSlot")
    if str(detail.get("status", "")).lower() not in _PRINT_UNDER_WAY:
        return reported
    job = current_print_job(detail)
    if not job or not job["use_matl_station"]:
        return reported
    mappings = job["material_mappings"]  # sent by the slicer, so not to be trusted
    slots = {m.get("toolId"): m["slotId"] for m in mappings
             if isinstance(m, dict) and m.get("slotId") in range(1, 5)} if isinstance(mappings, list) else {}
    if not slots:
        return reported
    in_use = set(slots.values())
    if len(in_use) > 1:
        in_use = {slots.get(tool) for tool in _tools_in_use(job, detail)}
    return in_use.pop() if len(in_use) == 1 else None


def _tools_in_use(job: dict, detail: dict) -> set[int]:
    """
    The tools that could be printing now. The AD5X's progress is how far it
    has read through the G-code, in whole percents rounded down, so compare it
    with where the tool changes are. A percent with one change in it counts as
    the new tool, because the change itself takes most of that time.
    """
    changes = tool_changes(job["gcode_path"]) if job["gcode_path"] else ()
    percent = int((detail.get("printProgress") or 0) * 100 + 1e-6)
    before = [tool for at, tool in changes if at * 100 < percent]
    during = [tool for at, tool in changes if percent <= at * 100 < percent + 1]
    if len(during) == 1 or not before:
        return set(during)
    return {before[-1], *during}


def owns_current_print(w: Who, detail: dict) -> bool:
    """The print's owner, or an admin (who may manage every print)."""
    return w.is_admin or _started_current_print(w, detail)


def _started_current_print(w: Who, detail: dict) -> bool:
    """
    Really the print's owner. For an admin, a print we can't trace to a
    job (started on the printer itself) counts too: nobody else queued it.
    """
    job = current_print_job(detail)
    if job is None:
        return w.is_admin
    return w.id is not None and job.get("owner_id") == w.id


async def owns_print_now(w: Who) -> bool:
    """owns_current_print against the printer's live state."""
    return w.is_admin or owns_current_print(w, await printer_link.detail())


def may(w: Who, permission: str, detail: dict) -> bool:
    """
    The one rule for the printer: granted the permission, or (for the
    ON_YOUR_OWN_PRINT ones) the owner of the print on the bed.
    """
    if w.may(permission):
        return True
    if permission == SEE_OTHER_PRINTS:
        return _started_current_print(w, detail)
    return permission in ON_YOUR_OWN_PRINT and owns_current_print(w, detail)


async def may_now(w: Who, permission: str) -> bool:
    """may() against the printer's live state, fetched only when it matters."""
    if w.may(permission):
        return True
    if permission not in ON_YOUR_OWN_PRINT:
        return False
    return may(w, permission, await printer_link.detail())


async def require_now(user: dict[str, Any], permission: str) -> None:
    if not await may_now(who(user), permission):
        raise HTTPException(status_code=403, detail=FORBIDDEN)


def print_rights(w: Who, detail: dict) -> dict[str, bool]:
    """may() for each ON_YOUR_OWN_PRINT permission, for /queue/status."""
    return {p: may(w, p, detail) for p in ON_YOUR_OWN_PRINT}


# -- Raw printer commands -----------------------------------------------------

# The permission each raw /control command needs. A command not listed here
# needs the print's ownership (or admin), as before permissions existed.
_COMMAND_PERMISSIONS: dict[str, str] = {
    "lightControl_cmd":   LIGHT,
    "jobCtl_cmd":         CONTROL_PRINTS,
    "temperatureCtl_cmd": SET_TEMPERATURE,
    "msConfig_cmd":       CHANGE_FILAMENT,
    "ms_cmd":             CHANGE_FILAMENT,
}


def command_permission(cmd: str, args: Any) -> str | None:
    """The permission a raw command needs, or None for 'the print's owner'."""
    if cmd == "stateCtrl_cmd" and isinstance(args, dict) and args.get("action") == "setClearPlatform":
        return CLEAR_BED
    return _COMMAND_PERMISSIONS.get(cmd)


async def may_send_command(w: Who, cmd: str, args: Any = None) -> bool:
    """Whether this user may send a raw command to the printer (see _COMMAND_PERMISSIONS)."""
    permission = command_permission(cmd, args)
    if permission is None:
        return await owns_print_now(w)
    return await may_now(w, permission)
