"""Explaining and dismissing the printer's error codes."""
import pytest

from app import printer_link
from app.config import settings
from app.printer_errors import describe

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
