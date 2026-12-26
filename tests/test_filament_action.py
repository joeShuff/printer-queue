"""Cancelling an IFS load or unload."""
import pytest

from app import printer_link


@pytest.fixture
def ifs(monkeypatch):
    """A fake printer in `state["action"]`; `state["sent"]` collects /control payloads."""
    state = {"action": 0, "sent": []}

    async def fake_proxy(path, body):
        if path == "/detail":
            return {"code": 0, "detail": {
                "status": "printing" if state["action"] == 4 else "ready",
                "hasMatlStation": True,
                "matlStationInfo": {"stateAction": state["action"], "slotInfos": []},
            }}
        state["sent"].append(body["payload"])
        return {"code": 0}

    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    return state


@pytest.mark.parametrize("action", [1, 2])
def test_cancels_a_load_or_unload(admin_client, ifs, action):
    ifs["action"] = action
    r = admin_client.post("/printer/filaments/action", json={"slot": 0, "action": "cancel"})
    assert r.status_code == 200
    assert ifs["sent"] == [{"cmd": "ms_cmd", "args": {"slot": 0, "action": 2}}]


@pytest.mark.parametrize("action", [0, 3, 4, 5, 6])
def test_nothing_is_sent_when_there_is_no_load_or_unload(admin_client, ifs, action):
    """4 is a normal print: a cancel must not reach the printer."""
    ifs["action"] = action
    r = admin_client.post("/printer/filaments/action", json={"slot": 0, "action": "cancel"})
    assert r.status_code == 409
    assert ifs["sent"] == []
