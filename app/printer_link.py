"""
Talking to the real printer's LAN API (port 8898 on the AD5X).
"""
import logging
from typing import Any

import aiohttp
from fastapi import HTTPException

from .config import settings

log = logging.getLogger("printer_link")

PRINTER_BASE = f"http://{settings.PRINTER_IP}:8898"


def printer_auth() -> dict[str, str]:
    """The printer's own credentials, for requests we make on a user's behalf."""
    return {"serialNumber": settings.PRINTER_SERIAL, "checkCode": settings.PRINTER_CHECK_CODE}


# Printer states in which a print is under way (compared in lower case).
_PRINT_UNDER_WAY = {"printing", "heating", "calibrating", "calibrate_doing", "pausing", "pause", "paused"}

_last_station: Any = None  # what _log_station last logged


def print_under_way(detail: dict) -> bool:
    return str(detail.get("status", "")).lower() in _PRINT_UNDER_WAY


def _log_station(result: Any) -> None:
    """
    Log what the printer says about its material station whenever that changes
    during a print, to find out if any of it follows colour changes.
    """
    global _last_station
    detail = result.get("detail") if isinstance(result, dict) else None
    if not isinstance(detail, dict) or not detail.get("matlStationInfo"):
        return
    if not print_under_way(detail):
        _last_station = None
        return
    station = (detail["matlStationInfo"], detail.get("indepMatlInfo"))
    if station != _last_station:
        _last_station = station
        log.info("Material station at progress %s (%s): matlStationInfo=%s indepMatlInfo=%s",
                 detail.get("printProgress"), detail.get("status"), *station)


async def fetch(path: str, body: dict) -> dict:
    """POST to the printer. Raises aiohttp's own errors if it can't be reached."""
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f"{PRINTER_BASE}{path}", json=body) as resp:
            result = await resp.json(content_type=None)
    if path == "/detail":
        _log_station(result)
    return result


async def proxy(path: str, body: dict) -> dict:
    """fetch() for request handlers: an unreachable printer becomes a 502."""
    try:
        return await fetch(path, body)
    except aiohttp.ClientError as exc:
        log.error("Proxy to %s%s failed: %s", PRINTER_BASE, path, exc)
        raise HTTPException(status_code=502, detail=f"Printer unreachable: {exc}")


async def detail() -> dict:
    """The printer's live /detail payload (the inner "detail" object)."""
    return (await proxy("/detail", printer_auth())).get("detail", {})
