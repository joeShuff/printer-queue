"""
Per-user print notifications, sent through Home Assistant.

An admin gives each user one or more Home Assistant notify actions (a phone,
or a notify group), and each user picks which events they hear about. A
background task watches the printer and tells the owner of the print on the
bed. A print we can't trace to a job, such as one started on the printer's
own screen, goes to the admins.

As an add-on, Home Assistant is reached through the Supervisor, which needs
`homeassistant_api: true` in the add-on's config.yaml. Elsewhere, set HA_URL
and HA_TOKEN.
"""
import asyncio
import logging
import os
import re
from typing import Any

import aiohttp
from fastapi import HTTPException

from . import access, printer_link, users_db
from .config import settings

log = logging.getLogger("notify")

FINISHED = "finished"
PAUSED = "paused"
PROBLEM = "problem"

# What a user can be told about, in the order the UI lists them.
EVENTS: dict[str, str] = {
    FINISHED: "Print finished",
    PAUSED:   "Print paused",
    PROBLEM:  "Printer reported an error",
}

# Admin setting: the Home Assistant camera whose picture goes with each one.
CAMERA = "notify_camera"

POLL_SECONDS = 10
# How often to look when the printer is off or nobody wants notifications.
IDLE_POLL_SECONDS = 60

_TARGET = re.compile(r"notify\.[a-z0-9_]+")
_CAMERA_ID = re.compile(r"camera\.[a-z0-9_]+")
# Not places a message can be sent without choosing something else first.
_NOT_TARGETS = {"notify.send_message", "notify.notify"}


# -- Input checks -------------------------------------------------------------

def clean_targets(targets: list[str]) -> list[str]:
    """Valid notify actions without repeats. Raises 422 on anything else."""
    for t in targets:
        if not _TARGET.fullmatch(t) or t in _NOT_TARGETS:
            raise HTTPException(status_code=422, detail=f"Not a Home Assistant notify action: {t}")
    return list(dict.fromkeys(targets))


def clean_events(events: list[str]) -> list[str]:
    """Known events only, in EVENTS order. Raises 422 on an unknown one."""
    unknown = set(events) - EVENTS.keys()
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown event: {', '.join(sorted(unknown))}")
    return [e for e in EVENTS if e in events]


def clean_camera(entity_id: str) -> str:
    """A camera entity id, or "" for no picture. Raises 422 on anything else."""
    if entity_id and not _CAMERA_ID.fullmatch(entity_id):
        raise HTTPException(status_code=422, detail=f"Not a Home Assistant camera: {entity_id}")
    return entity_id


# -- Home Assistant -----------------------------------------------------------

class HomeAssistantError(Exception):
    """Home Assistant can't be used right now. The message is fit for the admin to read."""


def _connection() -> tuple[str, str]:
    """The API's base URL and token."""
    if settings.HA_URL and settings.HA_TOKEN:
        return f"{settings.HA_URL.rstrip('/')}/api", settings.HA_TOKEN
    token = os.getenv("SUPERVISOR_TOKEN")
    if token:
        return "http://supervisor/core/api", token
    raise HomeAssistantError("Not connected to Home Assistant. Outside the add-on, set HA_URL and HA_TOKEN.")


async def _ha(method: str, path: str, body: dict | None = None) -> Any:
    base, token = _connection()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.request(method, f"{base}{path}", json=body,
                                       headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status in (401, 403):
                    raise HomeAssistantError(
                        "Home Assistant refused access. Update the add-on so it has the Home Assistant API "
                        "permission, or check HA_TOKEN if you set one.")
                if resp.status >= 400:
                    raise HomeAssistantError(f"Home Assistant answered with error {resp.status}")
                return await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
        raise HomeAssistantError(f"Can't reach Home Assistant: {exc or type(exc).__name__}") from exc


async def options() -> dict[str, Any]:
    """The notify actions and cameras an admin can choose from."""
    try:
        services, states = await asyncio.gather(_ha("GET", "/services"), _ha("GET", "/states"))
    except HomeAssistantError as exc:
        return {"available": False, "error": str(exc), "targets": [], "cameras": []}
    names = next((s["services"] for s in services if s["domain"] == "notify"), {})
    return {
        "available": True,
        "error": None,
        "targets": sorted({f"notify.{n}" for n in names} - _NOT_TARGETS),
        "cameras": sorted(s["entity_id"] for s in states if s["entity_id"].startswith("camera.")),
    }


async def send(targets: list[str], title: str, message: str) -> dict[str, str]:
    """Send to each target. Returns the ones that failed, with why."""
    body: dict[str, Any] = {"title": title, "message": message}
    camera = users_db.get_setting(CAMERA)
    if camera:
        body["data"] = {"image": f"/api/camera_proxy/{camera}"}

    async def one(target: str) -> tuple[str, str] | None:
        try:
            await _ha("POST", f"/services/{target.replace('.', '/', 1)}", body)
            return None
        except HomeAssistantError as exc:
            log.warning("Notification to %s failed: %s", target, exc)
            return target, str(exc)

    return dict(r for r in await asyncio.gather(*map(one, targets)) if r)


# -- Watching the printer -----------------------------------------------------

def _print_name(filename: str) -> str:
    return re.sub(r"(\.gcode)?\.(3mf|gcode|gx|g)$", "", filename, flags=re.IGNORECASE)


def _recipients(owner_id: int | None, event: str) -> list[str]:
    """Targets for this event: the owner's, or every admin's for a print with no known owner."""
    users = users_db.list_users()
    people = [u for u in users if u["id"] == owner_id] or [u for u in users if u["is_admin"]]
    return list(dict.fromkeys(
        t for u in people if not u["disabled"] and event in u["notify_events"] for t in u["notify_targets"]
    ))


class Watcher:
    """
    Turns successive /detail readings into events. The first reading only
    sets the scene, so a restart never repeats a notification.
    """

    def __init__(self) -> None:
        self._status: str | None = None
        self._error = ""
        self._printing = False  # a print has been under way since the last one ended
        self._owner_id: int | None = None
        self._file = ""

    def update(self, detail: dict) -> list[str]:
        """The events this reading brings."""
        status = str(detail.get("status") or "").lower()
        error = str(detail.get("errorCode") or "")
        first, last = self._status is None, self._status
        last_error = self._error
        self._status, self._error = status, error

        if status in ("printing", "pausing", "pause", "paused"):
            if not self._printing:
                self._printing, self._owner_id, self._file = True, None, ""
            # Keep what we learn: the printer may forget the file once it's done.
            self._file = detail.get("printFileName") or self._file
            job = access.current_print_job(detail)
            if job:
                self._owner_id = job.get("owner_id")

        events = []
        if status == "completed" and self._printing:
            events.append(FINISHED)
        if not first:
            if status in ("pause", "paused") and last not in ("pause", "paused"):
                events.append(PAUSED)
            if (error and error != last_error) or (status == "error" and last != "error" and not error):
                events.append(PROBLEM)
                if not self._printing:
                    # Before the first layer, or between prints: not the last print's owner.
                    job = access.current_print_job(detail)
                    self._owner_id = job.get("owner_id") if job else None
                    self._file = detail.get("printFileName") or ""
        if status in ("completed", "cancel", "ready", "idle"):
            self._printing = False
        return events

    def message(self, event: str) -> tuple[str, str]:
        name = _print_name(self._file) or "Your print"
        if event == FINISHED:
            return "Print finished", f"{name} has finished printing."
        if event == PAUSED:
            return "Print paused", f"{name} is paused."
        code = f" ({self._error})" if self._error else ""
        during = f" during {name}" if self._file else ""
        return "Printer needs attention", f"The printer reported an error{code}{during}."

    async def poll(self) -> None:
        detail = (await printer_link.fetch("/detail", printer_link.printer_auth())).get("detail")
        if not detail:
            return
        for event in self.update(detail):
            targets = _recipients(self._owner_id, event)
            log.info("Print %s: notifying %d target(s)", event, len(targets))
            await send(targets, *self.message(event))


def _wanted() -> bool:
    return bool(settings.PRINTER_IP) and any(
        u["notify_targets"] and u["notify_events"] and not u["disabled"] for u in users_db.list_users())


async def watch() -> None:
    """Runs for the life of the app."""
    watcher = Watcher()
    while True:
        delay = IDLE_POLL_SECONDS
        try:
            if _wanted():
                await watcher.poll()
                delay = POLL_SECONDS
            else:
                watcher = Watcher()  # don't act on an old reading when switched back on
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass  # printer off or unreachable; keep the last reading and try again
        except Exception:
            log.exception("Notification check failed")
        await asyncio.sleep(delay)
