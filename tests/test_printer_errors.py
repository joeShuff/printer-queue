"""Explaining and dismissing the printer's error codes."""
import pytest

from app import printer_link
from app.config import settings
from app.printer_errors import describe, filament_out

from .test_permissions import _grant


@pytest.fixture
def failing(monkeypatch):
    """A fake printer showing `state["code"]`; `state["sent"]` collects /control payloads."""
    state = {"code": "E0108", "sent": []}

    async def fake_proxy(path, body):
        if path == "/detail":
            return {"code": 0, "detail": {"status": "error", "errorCode": state["code"]}}
        state["sent"].append(body["payload"])
        return {"code": 0}

    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")
    return state


def test_describe():
    assert describe("E0100")["message"] == "IFS slot 1 took too long to feed filament."
    assert describe("E0107")["url"].endswith("#e0107-channel-4-retracting-timeout")
    assert describe("E9999") is None
    assert describe("") is None


def test_status_explains_the_error(admin_client, failing):
    p = admin_client.get("/queue/status").json()["printer"]
    assert p["error_code"] == "E0108"
    assert p["error"]["message"] == "Filament didn't reach the extruder."
    failing["code"] = "E9999"
    p = admin_client.get("/queue/status").json()["printer"]
    assert p["error_code"] == "E9999" and p["error"] is None


def test_dismiss_sends_the_current_code(admin_client, failing):
    assert admin_client.post("/printer/error/dismiss").status_code == 200
    assert failing["sent"] == [
        {"cmd": "errorCodeCtrl_cmd", "args": {"action": "clearErrorCode", "errorCode": "E0108"}}]


@pytest.mark.parametrize("code", ["", "E0088", "E9999"])
def test_nothing_sent_without_a_known_error(admin_client, failing, code):
    failing["code"] = code
    assert admin_client.post("/printer/error/dismiss").status_code == 409
    assert failing["sent"] == []


def test_dismiss_needs_control_prints(admin_client, user_client, failing):
    assert user_client.post("/printer/error/dismiss").status_code == 403
    _grant(admin_client, user_client, "control_prints")
    assert user_client.post("/printer/error/dismiss").status_code == 200


def _out_of_filament(**changes):
    """What a real AD5X reported when slot 1 ran out during a print."""
    return {
        "status": "pause", "errorCode": "", "hasMatlStation": True, "hasRightFilament": False,
        "matlStationInfo": {
            "currentLoadSlot": 1, "currentSlot": 1, "slotCnt": 4, "stateAction": 6, "stateStep": 0,
            "slotInfos": [
                {"hasFilament": False, "materialColor": "#FFFFFF", "materialName": "PLA", "slotId": 1},
                {"hasFilament": True, "materialColor": "#FEF043", "materialName": "PLA", "slotId": 2},
                {"hasFilament": True, "materialColor": "#161616", "materialName": "PETG", "slotId": 3},
                {"hasFilament": False, "materialColor": "#F330F9", "materialName": "PLA", "slotId": 4},
            ],
        }, **changes}


def test_filament_out():
    """Each step as a real AD5X reported it, from running out to printing again."""
    assert filament_out(_out_of_filament()) == {"slot": 1, "refilled": False}
    refilled = _out_of_filament()
    refilled["matlStationInfo"]["slotInfos"][0]["hasFilament"] = True
    assert filament_out(refilled) == {"slot": 1, "refilled": True}
    assert filament_out({**refilled, "status": "heating"}) is None
    assert filament_out({**refilled, "status": "printing", "hasRightFilament": True}) is None
    # Paused by hand.
    assert filament_out({**refilled, "hasRightFilament": True}) is None


def test_filament_out_needs_the_sensor_and_a_slot():
    assert filament_out(_out_of_filament(hasRightFilament=None)) is None
    assert filament_out(_out_of_filament(errorCode="E0100")) is None
    assert filament_out(_out_of_filament(matlStationInfo={"currentLoadSlot": 0, "slotInfos": []})) is None
    assert filament_out({"status": "pause", "hasRightFilament": False}) is None


def test_status_names_the_empty_slot(admin_client, monkeypatch):
    async def fake_proxy(path, body):
        return {"code": 0, "detail": _out_of_filament()}

    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")
    p = admin_client.get("/queue/status").json()["printer"]
    assert p["filament_out"] == {"slot": 1, "refilled": False} and p["error_code"] == ""
