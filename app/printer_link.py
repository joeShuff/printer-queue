"""
Talking to the real printer's LAN API (port 8898 on the AD5X).
"""
import logging

import aiohttp
from fastapi import HTTPException

from .config import settings

log = logging.getLogger("printer_link")

PRINTER_BASE = f"http://{settings.PRINTER_IP}:8898"


def printer_auth() -> dict[str, str]:
    """The printer's own credentials, for requests we make on a user's behalf."""
    return {"serialNumber": settings.PRINTER_SERIAL, "checkCode": settings.PRINTER_CHECK_CODE}


async def fetch(path: str, body: dict) -> dict:
    """POST to the printer. Raises aiohttp's own errors if it can't be reached."""
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f"{PRINTER_BASE}{path}", json=body) as resp:
            return await resp.json(content_type=None)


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
