"""Filament details in /queue/status."""
from app import printer_link
from app.config import settings


def _status(client, monkeypatch, **detail):
    async def fake_proxy(path, body):
        return {"code": 0, "detail": {"status": "printing", **detail}}
    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")
    return client.get("/queue/status").json()["printer"]


def test_weight_and_extruder_sensor(admin_client, monkeypatch):
    p = _status(admin_client, monkeypatch, estimatedRightWeight=18.2, hasRightFilament=False)
    assert p["print_weight"] == 18.2
    assert p["extruder_has_filament"] is False


def test_extruder_sensor_not_reported(admin_client, monkeypatch):
    assert _status(admin_client, monkeypatch)["extruder_has_filament"] is None
