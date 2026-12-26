"""Per-user notifications: who is told about what, and how it reaches Home Assistant."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from app import db, main, notify, users_db
from app.config import settings

from .conftest import add_job

NAME = "benchy.gcode.3mf"


@pytest.fixture
def ha(monkeypatch):
    """A fake Home Assistant that records the notifications it's asked to send."""
    sent = []

    async def fake(method, path, body=None):
        if path == "/services":
            return [{"domain": "light", "services": {"turn_on": {}}},
                    {"domain": "notify", "services": {"send_message": {}, "notify": {}, "joe_devices": {}, "bob_phone": {}}}]
        if path == "/states":
            return [{"entity_id": "camera.printer"}, {"entity_id": "light.hall"}]
        if path.endswith("/broken"):
            raise notify.HomeAssistantError("Home Assistant answered with error 400")
        sent.append((path, body))
        return []

    monkeypatch.setattr(notify, "_ha", fake)
    return sent


@pytest.fixture
def people(admin_client, user_client):
    """Admin's notifications go to joe_devices, Bob's to bob_phone."""
    for c, target in ((admin_client, "notify.joe_devices"), (user_client, "notify.bob_phone")):
        r = admin_client.patch(f"/admin/users/{c.user['id']}", json={"notify_targets": [target]})
        assert r.status_code == 200, r.text
        r = c.put("/auth/notifications", json={"events": list(notify.EVENTS)})
        assert r.status_code == 200, r.text
    return admin_client, user_client


def _queue_print(owner_id, name=NAME):
    job = add_job(owner_id, name)
    db.set_status(job["id"], "sent")
    users_db.set_setting("current_job_id", str(job["id"]))
    return job


def _run(monkeypatch, *readings, file=NAME):
    """Feed the watcher a series of /detail readings: a status, or a dict."""
    queue = [{"printFileName": file, **(r if isinstance(r, dict) else {"status": r})} for r in readings]

    async def fetch(path, body):
        return {"code": 0, "detail": queue.pop(0)}

    monkeypatch.setattr(notify.printer_link, "fetch", fetch)
    watcher = notify.Watcher()

    async def go():
        for _ in readings:
            await watcher.poll()

    asyncio.run(go())


def _titles(sent):
    return [(path.rsplit("/", 1)[1], body["title"]) for path, body in sent]


def test_owner_is_told_once_when_their_print_finishes(people, ha, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "heating", "printing", "printing", "completed", "completed", "ready")
    assert ha == [("/services/notify/bob_phone",
                   {"title": "Print finished", "message": "benchy has finished printing."})]


def test_finished_even_if_the_printer_forgets_the_file(people, ha, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", {"status": "completed", "printFileName": ""})
    assert ha[0][1]["message"] == "benchy has finished printing."


def test_untracked_print_goes_to_admins(people, ha, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", "completed", file="from-the-touchscreen.gcode")
    assert _titles(ha) == [("joe_devices", "Print finished")]


def test_next_print_does_not_inherit_the_last_owner(people, ha, monkeypatch):
    _queue_print(people[1].user["id"])
    other = {"printFileName": "touchscreen.gcode"}
    _run(monkeypatch, "printing", "completed", {"status": "printing", **other}, {"status": "completed", **other})
    assert _titles(ha) == [("bob_phone", "Print finished"), ("joe_devices", "Print finished")]


def test_cancelled_print_is_not_finished(people, ha, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", "cancel", "completed", "ready")
    assert ha == []


def test_restart_after_a_print_does_not_announce_it(people, ha, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "completed", "completed")
    _run(monkeypatch, "paused", "paused")
    _run(monkeypatch, {"status": "error", "errorCode": "E0100"})
    assert ha == []


def test_pause_and_error_each_told_once(people, ha, monkeypatch):
    _queue_print(people[1].user["id"])
    err = {"status": "pause", "errorCode": "E0100"}
    _run(monkeypatch, "printing", "pausing", "pause", err, err, "printing", "pause")
    assert _titles(ha) == [("bob_phone", "Print paused"), ("bob_phone", "Printer needs attention"),
                           ("bob_phone", "Print paused")]
    assert ha[1][1]["message"] == "The printer reported an error (E0100) during benchy."


def test_error_between_prints_goes_to_admins(people, ha, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", "cancel",
         {"status": "ready", "printFileName": ""}, {"status": "error", "errorCode": "E0108", "printFileName": ""})
    assert _titles(ha) == [("joe_devices", "Printer needs attention")]
    assert ha[0][1]["message"] == "The printer reported an error (E0108)."


def test_only_chosen_events_and_finished_by_default(admin_client, user_client, ha, monkeypatch):
    admin_client.patch(f"/admin/users/{user_client.user['id']}", json={"notify_targets": ["notify.bob_phone"]})
    _queue_print(user_client.user["id"])
    _run(monkeypatch, "printing", "pause", "printing", "completed")
    assert _titles(ha) == [("bob_phone", "Print finished")]


def test_disabled_user_hears_nothing(people, ha, monkeypatch):
    admin, bob = people
    _queue_print(bob.user["id"])
    admin.patch(f"/admin/users/{bob.user['id']}", json={"disabled": True})
    _run(monkeypatch, "printing", "completed")
    assert ha == []


def test_camera_picture(people, ha, monkeypatch):
    admin, bob = people
    assert admin.put("/admin/settings", json={"notify_camera": "camera.printer"}).json()["notify_camera"] == "camera.printer"
    assert admin.put("/admin/settings", json={"notify_camera": "../x"}).status_code == 422
    _queue_print(bob.user["id"])
    _run(monkeypatch, "printing", "completed")
    assert ha[0][1]["data"] == {"image": "/api/camera_proxy/camera.printer"}


def test_choosing_targets_is_admin_only_and_checked(admin_client, user_client, ha):
    url = f"/admin/users/{user_client.user['id']}"
    assert user_client.patch(url, json={"notify_targets": ["notify.joe_devices"]}).status_code == 403
    assert user_client.get("/admin/notifications").status_code == 403
    assert user_client.post(f"{url}/notify-test").status_code == 403
    for bad in ("light.turn_on", "notify.a,b", "notify.x/../../y", "notify.send_message"):
        assert admin_client.patch(url, json={"notify_targets": [bad]}).status_code == 422
    assert user_client.put("/auth/notifications", json={"events": ["lunch"]}).status_code == 422


def test_options_and_test_message(admin_client, user_client, ha):
    o = admin_client.get("/admin/notifications").json()
    assert o["available"] and o["targets"] == ["notify.bob_phone", "notify.joe_devices"] and o["cameras"] == ["camera.printer"]
    url = f"/admin/users/{user_client.user['id']}"
    assert admin_client.post(f"{url}/notify-test").status_code == 409
    admin_client.patch(url, json={"notify_targets": ["notify.broken", "notify.bob_phone"]})
    r = admin_client.post(f"{url}/notify-test")
    assert r.status_code == 502 and "notify.broken" in r.json()["detail"]
    assert _titles(ha) == [("bob_phone", "Print queue test")]  # the working one still got it


def test_without_home_assistant_it_says_why(admin_client, monkeypatch):
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    o = admin_client.get("/admin/notifications").json()
    assert o["available"] is False and "HA_URL" in o["error"]


def test_connection_prefers_ha_url_then_supervisor(monkeypatch):
    monkeypatch.setenv("SUPERVISOR_TOKEN", "sup")
    assert notify._connection() == ("http://supervisor/core/api", "sup")
    monkeypatch.setattr(settings, "HA_URL", "http://ha:8123/")
    monkeypatch.setattr(settings, "HA_TOKEN", "tok")
    assert notify._connection() == ("http://ha:8123/api", "tok")


@pytest.mark.parametrize("ingress", [True, False])
def test_only_one_addon_process_watches(client, monkeypatch, ingress):
    started = []

    async def fake_watch():
        started.append(1)

    monkeypatch.setattr(notify, "watch", fake_watch)
    monkeypatch.setenv("INGRESS_MODE", "true" if ingress else "")
    with TestClient(main.app) as c:
        c.get("/health")
    assert started == ([] if ingress else [1])


def test_users_from_before_notifications_are_migrated(admin_client):
    conn = db.get_conn()
    conn.execute("ALTER TABLE users DROP COLUMN notify_targets")
    conn.execute("ALTER TABLE users DROP COLUMN notify_events")
    users_db.migrate(conn)
    u = users_db.get_user(admin_client.user["id"])
    assert u["notify_targets"] == [] and u["notify_events"] == ["finished"]
