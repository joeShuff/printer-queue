"""
Per-user print notifications, sent with Apprise (https://appriseit.com).

Each user saves their own Apprise URLs and picks which events they hear
about. A background task watches the printer and tells the owner of the print
on the bed. A print we can't trace to a job, such as one started on the
printer's own screen, goes to the admins.

If there's a camera, the message goes with a picture from it, on services that
take pictures.

The URLs often hold passwords, so nobody but their owner is ever shown them.
"""
import asyncio
import logging
import re
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

import aiohttp
import apprise
from fastapi import HTTPException

from . import access, printer_link, users_db
from .config import settings
from .printer_errors import filament_out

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

# Apprise's own type for each event. Webhooks receive it as "type".
_TYPES = {
    FINISHED: apprise.NotifyType.SUCCESS,
    PAUSED:   apprise.NotifyType.WARNING,
    PROBLEM:  apprise.NotifyType.FAILURE,
}

MAX_URLS = 10
POLL_SECONDS = 10
# How often to look when the printer is off or nobody wants notifications.
IDLE_POLL_SECONDS = 60

_ASSET = apprise.AppriseAsset(app_id="Print Queue", app_desc="AD5X Print Queue")
# Reads and writes key files at paths given in the URL.
_REFUSED_SCHEMAS = ("vapid",)


# -- Input checks -------------------------------------------------------------

def _service(url: str) -> "apprise.NotifyBase | None":
    """
    The Apprise service for a URL, or None if we won't use it. Any user can
    save a URL, so ones that name a file for the server to read (a Discord
    ?template=, an FCM ?keyfile=) are refused: they could send it anywhere.
    """
    if url.split(":", 1)[0].strip().lower() in _REFUSED_SCHEMAS:
        return None
    # Apprise logs a URL it can't read in full, and it may hold a password.
    apprise.logger.disabled = True
    try:
        service = apprise.Apprise.instantiate(url, asset=_ASSET)
    finally:
        apprise.logger.disabled = False
    if service is None or any(isinstance(v, apprise.AppriseAttachment) and len(v) for v in vars(service).values()):
        return None
    return service


def clean_urls(urls: list[str]) -> list[str]:
    """Usable Apprise URLs without blanks or repeats. Raises 422 on anything else."""
    urls = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
    if len(urls) > MAX_URLS:
        raise HTTPException(status_code=422, detail=f"You can have up to {MAX_URLS} URLs")
    for i, url in enumerate(urls, 1):
        if len(url.splitlines()) > 1 or _service(url) is None:
            raise HTTPException(status_code=422, detail=f"URL {i} isn't an Apprise URL this server can use")
    return urls


def clean_events(events: list[str]) -> list[str]:
    """Known events only, in EVENTS order. Raises 422 on an unknown one."""
    unknown = set(events) - EVENTS.keys()
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown event: {', '.join(sorted(unknown))}")
    return [e for e in EVENTS if e in events]


# -- Sending ------------------------------------------------------------------

# Takes a JPEG from the camera, or returns None if there isn't one to be had.
Snapshot = Callable[[], Awaitable[bytes | None]]


async def send(urls: list[str], title: str, message: str,
               kind: apprise.NotifyType = apprise.NotifyType.INFO, picture: bytes | None = None) -> list[str]:
    """Send to each URL, with the picture where the service takes one. Names the ones that failed."""
    if not picture:
        return await _send(urls, title, message, kind, None)
    # A real file, as some services can't send an attachment held in memory.
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "print.jpg"
        path.write_bytes(picture)
        return await _send(urls, title, message, kind, str(path))


async def _send(urls: list[str], title: str, message: str, kind: apprise.NotifyType, picture: str | None) -> list[str]:
    async def one(number: int, url: str) -> str | None:
        service = _service(url)
        if service is None:
            return f"URL {number} (no longer supported)"
        sender = apprise.Apprise(asset=_ASSET)
        sender.add(service)
        text = {"body": message, "title": title, "notify_type": kind}
        if picture and service.attachment_support:
            if await sender.async_notify(**text, attach=picture):
                return None
            # Perhaps the picture was refused. Better a message twice than none.
            log.info("URL %d (%s) failed with a picture; trying without", number, service.service_name)
        if await sender.async_notify(**text):
            return None
        # Not the URL itself, nor its host: for some services that's the secret.
        failed = f"URL {number} ({service.service_name})"
        log.warning("Notification to %s failed", failed)
        return failed

    return [f for f in await asyncio.gather(*(one(i, u) for i, u in enumerate(urls, 1))) if f]


# -- Watching the printer -----------------------------------------------------

def _print_name(filename: str) -> str:
    return re.sub(r"(\.gcode)?\.(3mf|gcode|gx|g)$", "", filename, flags=re.IGNORECASE)


def _recipients(owner_id: int | None, event: str) -> list[str]:
    """URLs for this event: the owner's, or every admin's for a print with no known owner."""
    users = users_db.list_users()
    people = [u for u in users if u["id"] == owner_id] or [u for u in users if u["is_admin"]]
    return list(dict.fromkeys(
        url for u in people if not u["disabled"] and event in u["notify_events"] for url in u["notify_urls"]
    ))


class Watcher:
    """
    Turns successive /detail readings into events. The first reading only
    sets the scene, so a restart never repeats a notification.
    """

    def __init__(self) -> None:
        self._status: str | None = None
        self._error = ""
        self._filament_out: dict | None = None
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
        self._filament_out = filament_out(detail)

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
            if self._filament_out and not self._filament_out["refilled"]:
                return "Print paused", f"{name} is paused. Slot {self._filament_out['slot']} ran out of filament."
            return "Print paused", f"{name} is paused."
        code = f" ({self._error})" if self._error else ""
        during = f" during {name}" if self._file else ""
        return "Printer needs attention", f"The printer reported an error{code}{during}."

    async def poll(self, snapshot: Snapshot) -> None:
        detail = (await printer_link.fetch("/detail", printer_link.printer_auth())).get("detail")
        if not detail:
            return
        for event in self.update(detail):
            urls = _recipients(self._owner_id, event)
            log.info("Print %s: notifying %d URL(s)", event, len(urls))
            if urls:
                await send(urls, *self.message(event), _TYPES[event], await snapshot())


def _wanted() -> bool:
    return bool(settings.PRINTER_IP) and any(
        u["notify_urls"] and u["notify_events"] and not u["disabled"] for u in users_db.list_users())


async def watch(snapshot: Snapshot) -> None:
    """Runs for the life of the app."""
    watcher = Watcher()
    while True:
        delay = IDLE_POLL_SECONDS
        try:
            if _wanted():
                await watcher.poll(snapshot)
                delay = POLL_SECONDS
            else:
                watcher = Watcher()  # don't act on an old reading when switched back on
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass  # printer off or unreachable; keep the last reading and try again
        except Exception:
            log.exception("Notification check failed")
        await asyncio.sleep(delay)
