"""Changing speed, Z offset and fans during a print."""
import pytest

from app import printer_link
from app.config import settings

from .test_permissions import _grant


@pytest.fixture
def running(monkeypatch):
    """A fake printer mid-print; `state["sent"]` collects printerCtl_cmd args."""
    state = {"status": "printing", "sent": []}

    async def fake_proxy(path, body):
        if path == "/detail":
            return {"code": 0, "detail": {"status": state["status"], "zAxisCompensation": 0.05}}
        assert body["payload"]["cmd"] == "printerCtl_cmd"
        state["sent"].append(body["payload"]["args"])
        return {"code": 0}

    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")
    return state


def test_only_the_given_values_change(admin_client, running):
    assert admin_client.post("/printer/adjust", json={"speed": 80}).status_code == 200
    assert admin_client.post("/printer/adjust", json={"z_offset": 0, "cooling_fan": 0}).status_code == 200
    assert running["sent"] == [
        {"zAxisCompensation": -200, "speed": 80, "chamberFan": -200, "coolingFan": -200},
        {"zAxisCompensation": 0, "speed": -200, "chamberFan": -200, "coolingFan": 0},
    ]


@pytest.mark.parametrize("body", [
    {}, {"speed": 49}, {"speed": 151}, {"cooling_fan": 101}, {"chamber_fan": -1},
    {"z_offset": 5.1}, {"z_offset": -0.5},  # -0.5 is 0.55 mm away from the current 0.05
])
def test_bad_values_never_reach_the_printer(admin_client, running, body):
    assert admin_client.post("/printer/adjust", json=body).status_code == 422
    assert running["sent"] == []


def test_z_offset_may_move_half_a_millimetre(admin_client, running):
    assert admin_client.post("/printer/adjust", json={"z_offset": -0.45}).status_code == 200


@pytest.mark.parametrize("status", ["ready", "pause", "heating", "completed"])
def test_only_while_printing(admin_client, running, status):
    running["status"] = status
    assert admin_client.post("/printer/adjust", json={"speed": 80}).status_code == 409
    assert running["sent"] == []


def test_needs_control_prints(admin_client, user_client, running):
    assert user_client.post("/printer/adjust", json={"speed": 80}).status_code == 403
    _grant(admin_client, user_client, "control_prints")
    assert user_client.post("/printer/adjust", json={"speed": 80}).status_code == 200
