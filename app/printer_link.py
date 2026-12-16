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


async def proxy(path: str, body: dict) -> dict:
    url = f"{PRINTER_BASE}{path}"
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=body) as resp:
                return await resp.json(content_type=None)
    except aiohttp.ClientError as exc:
        log.error("Proxy to %s failed: %s", url, exc)
        raise HTTPException(status_code=502, detail=f"Printer unreachable: {exc}")


async def detail() -> dict:
    """The printer's live /detail payload (the inner "detail" object)."""
    return (await proxy("/detail", printer_auth())).get("detail", {})
