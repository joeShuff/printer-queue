"""
Logs what the printer says about its material station during a print.

Temporary: it is here to find out which field, if any, follows the colours of
a multi-colour print. Remove it once that is known.
"""
import asyncio
import logging
import time

import aiohttp

from . import printer_link
from .config import settings

log = logging.getLogger("station")

POLL_SECONDS = 5
IDLE_POLL_SECONDS = 30

# Printer states in which a print is under way.
_PRINT_UNDER_WAY = ("printing", "heating", "calibrating", "calibrate_doing", "busy", "pausing", "pause", "paused")


def describe(detail: dict) -> str:
    """The fields that could say which slot is in use, on one line."""
    station = detail.get("matlStationInfo") or {}
    fields = {name: station.get(name) for name in ("currentLoadSlot", "currentSlot", "stateAction", "stateStep")}
    fields["hasRightFilament"] = detail.get("hasRightFilament")
    fields["slotsWithFilament"] = [s.get("slotId") for s in station.get("slotInfos") or [] if s.get("hasFilament")]
    fields["indepMatlInfo"] = detail.get("indepMatlInfo")
    fields["status"] = detail.get("status")
    return " ".join(f"{name}={value}" for name, value in fields.items())


async def watch() -> None:
    """Runs for the life of the app, whether or not a panel is open."""
    last = None
    while True:
        delay = IDLE_POLL_SECONDS
        try:
            if settings.PRINTER_IP:
                detail = (await printer_link.fetch("/detail", printer_link.printer_auth())).get("detail") or {}
                printing = str(detail.get("status", "")).lower() in _PRINT_UNDER_WAY
                if printing:
                    delay = POLL_SECONDS
                line = describe(detail)
                # One more line when the print ends, then quiet until the next.
                if line != last and (printing or last):
                    log.info("%s progress=%.4f layer=%s %s", time.strftime("%H:%M:%S"),
                             detail.get("printProgress") or 0, detail.get("printLayer"), line)
                last = line if printing else None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass  # printer off or unreachable; try again
        except Exception:
            log.exception("Material station check failed")
        await asyncio.sleep(delay)
