"""The material station log, used to find which field follows the colours of a print."""
import asyncio

import aiohttp
import pytest

from app import printer_link, station_log
from app.config import settings


def _detail(load_slot, status="printing", right=True, slots=(1, 2, 3)):
    return {"detail": {
        "status": status, "printProgress": 0.5, "printLayer": 7, "hasRightFilament": right,
        "matlStationInfo": {
            "currentLoadSlot": load_slot, "currentSlot": 1, "stateAction": 4, "stateStep": 0,
            "slotInfos": [{"slotId": n, "hasFilament": n in slots} for n in (1, 2, 3, 4)],
        }}}


def _watch(monkeypatch, caplog, readings):
    """Feed these readings to the watcher. Returns what it logged and how long it waited each time."""
    readings, waits = iter(readings), []

    async def fetch(path, body):
        reading = next(readings, None)
        if reading is None:
            raise asyncio.CancelledError
        if isinstance(reading, Exception):
            raise reading
        return reading

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(printer_link, "fetch", fetch)
    monkeypatch.setattr(station_log.asyncio, "sleep", sleep)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")
    caplog.set_level("INFO", logger="station")
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(station_log.watch())
    return [r.getMessage() for r in caplog.records], waits


def test_logs_each_change_during_a_print(monkeypatch, caplog):
    lines, waits = _watch(monkeypatch, caplog, [
        _detail(0, "ready"), _detail(0, "ready"),
        _detail(1), _detail(1), _detail(3), _detail(3, right=False), _detail(3, slots=(1, 2)),
        _detail(0, "completed"), _detail(0, "ready"),
    ])
    assert [line.split("currentLoadSlot=")[1][0] for line in lines] == ["1", "3", "3", "3", "0"]
    assert "progress=0.5000 layer=7" in lines[0]
    assert "hasRightFilament=True slotsWithFilament=[1, 2, 3]" in lines[1]
    assert "hasRightFilament=False" in lines[2]
    assert "slotsWithFilament=[1, 2]" in lines[3]
    assert waits == [30, 30, 5, 5, 5, 5, 5, 30, 30]


def test_keeps_going_when_the_printer_misbehaves(monkeypatch, caplog):
    lines, _ = _watch(monkeypatch, caplog, [
        aiohttp.ClientError(), asyncio.TimeoutError(), {}, {"detail": None}, {"detail": {"status": "printing"}}, _detail(2)])
    assert len(lines) == 2 and "currentLoadSlot=2" in lines[1]
