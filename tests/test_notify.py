"""Per-user notifications: who is told about what, and that Apprise delivers it."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from app import db, main, notify, users_db

from .conftest import add_job

NAME = "benchy.gcode.3mf"


@pytest.fixture
def hook():
    """A real local webhook server. `got` lists (path, JSON body); /broken answers 500."""
    got = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            broken = self.path == "/broken"
            if not broken:
                got.append((self.path, body))
            self.send_response(500 if broken else 200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    server.got = got
    server.at = lambda name: f"json://127.0.0.1:{server.server_port}/{name}"
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def people(admin_client, user_client, hook):
    """Admin's notifications go to /joe, Bob's to /bob, for every event."""
    for c, name in ((admin_client, "joe"), (user_client, "bob")):
        r = c.put("/auth/notifications", json={"urls": [hook.at(name)], "events": list(notify.EVENTS)})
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


def _titles(hook):
    return [(path.strip("/"), body["title"]) for path, body in hook.got]


def test_owner_is_told_once_when_their_print_finishes(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "heating", "printing", "printing", "completed", "completed", "ready")
    assert _titles(hook) == [("bob", "Print finished")]
    assert hook.got[0][1]["message"] == "benchy has finished printing."


def test_finished_even_if_the_printer_forgets_the_file(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", {"status": "completed", "printFileName": ""})
    assert hook.got[0][1]["message"] == "benchy has finished printing."


def test_untracked_print_goes_to_admins(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", "completed", file="from-the-touchscreen.gcode")
    assert _titles(hook) == [("joe", "Print finished")]


def test_next_print_does_not_inherit_the_last_owner(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    other = {"printFileName": "touchscreen.gcode"}
    _run(monkeypatch, "printing", "completed", {"status": "printing", **other}, {"status": "completed", **other})
    assert _titles(hook) == [("bob", "Print finished"), ("joe", "Print finished")]


def test_cancelled_print_is_not_finished(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", "cancel", "completed", "ready")
    assert hook.got == []


def test_restart_after_a_print_does_not_announce_it(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "completed", "completed")
    _run(monkeypatch, "paused", "paused")
    _run(monkeypatch, {"status": "error", "errorCode": "E0100"})
    assert hook.got == []


def test_pause_and_error_each_told_once(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    err = {"status": "pause", "errorCode": "E0100"}
    _run(monkeypatch, "printing", "pausing", "pause", err, err, "printing", "pause")
    assert _titles(hook) == [("bob", "Print paused"), ("bob", "Printer needs attention"),
                           ("bob", "Print paused")]
    assert hook.got[1][1]["message"] == "The printer reported an error (E0100) during benchy."


def test_error_between_prints_goes_to_admins(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", "cancel",
         {"status": "ready", "printFileName": ""}, {"status": "error", "errorCode": "E0108", "printFileName": ""})
    assert _titles(hook) == [("joe", "Printer needs attention")]
    assert hook.got[0][1]["message"] == "The printer reported an error (E0108)."


def test_only_chosen_events_and_finished_by_default(admin_client, user_client, hook, monkeypatch):
    user_client.put("/auth/notifications", json={"urls": [hook.at("bob")]})
    _queue_print(user_client.user["id"])
    _run(monkeypatch, "printing", "pause", "printing", "completed")
    assert _titles(hook) == [("bob", "Print finished")]


def test_disabled_user_hears_nothing(people, hook, monkeypatch):
    admin, bob = people
    _queue_print(bob.user["id"])
    admin.patch(f"/admin/users/{bob.user['id']}", json={"disabled": True})
    _run(monkeypatch, "printing", "completed")
    assert hook.got == []


def test_each_event_has_its_apprise_type(people, hook, monkeypatch):
    _queue_print(people[1].user["id"])
    _run(monkeypatch, "printing", "pause", {"status": "printing", "errorCode": "E0100"}, "completed")
    assert [body["type"] for _, body in hook.got] == ["warning", "failure", "success"]


def test_urls_are_private_to_their_owner(people, hook):
    admin, bob = people
    url = hook.at("bob")
    assert bob.get("/auth/notifications").json()["urls"] == [url]
    for r in (admin.get("/admin/users"), admin.get("/auth/notifications"), bob.get("/auth/me"),
              admin.patch(f"/admin/users/{bob.user['id']}", json={"upload_limit": 3})):
        assert r.status_code == 200 and "/bob" not in r.text


def test_urls_and_events_are_saved_separately(user_client, hook):
    user_client.put("/auth/notifications", json={"urls": [f" {hook.at('a,b')} ", "", hook.at("a,b"), hook.at("c")]})
    d = user_client.put("/auth/notifications", json={"events": ["problem"]}).json()
    assert d["urls"] == [hook.at("a,b"), hook.at("c")]
    assert [e["name"] for e in d["events"] if e["on"]] == ["problem"]
    assert user_client.put("/auth/notifications", json={"urls": []}).json()["urls"] == []


@pytest.mark.parametrize("url", [
    "not a url",
    "nosuchservice://x",
    "json://ok/1\njson://ok/2",
    # These name a file on the server.
    "discord://123456789012345678901234/abcdefghijklmnopqrstuvwxyz?template=/data/options.json",
    "slack://T1JJ3T3L2/A1BRTD4JD/TIiajkdnlazkcOXrIdevi7FQ/?template=/data/options.json",
    "tgram://123456789:abcdefg_hijklmnop/12345678/?template=/data/options.json",
    "workflows://host:443/workflow1a/signature/?template=/data/options.json",
    "fcm://project/device?mode=oauth2&keyfile=/data/options.json",
    "vapid://me@example.com/you@example.com?keyfile=/data/options.json",
])
def test_unusable_urls_are_refused(user_client, url):
    assert user_client.put("/auth/notifications", json={"urls": [url]}).status_code == 422


@pytest.mark.parametrize("url", [
    "discord://123456789012345678901234/abcdefghijklmnopqrstuvwxyz",
    "slack://T1JJ3T3L2/A1BRTD4JD/TIiajkdnlazkcOXrIdevi7FQ/",
    "tgram://123456789:abcdefg_hijklmnop/12345678/",
    "workflows://host:443/workflow1a/signature/",
    "ntfy://my-topic",
])
def test_ordinary_services_are_accepted(user_client, url):
    r = user_client.put("/auth/notifications", json={"urls": [url]})
    assert r.status_code == 200, r.text


def test_a_mistyped_url_is_not_logged(user_client, caplog):
    user_client.put("/auth/notifications", json={"urls": ["mailtoo://joe:hunter2@example.com"]})
    assert "hunter2" not in caplog.text


def test_too_many_urls_and_unknown_events(user_client, hook):
    urls = [hook.at(str(i)) for i in range(notify.MAX_URLS + 1)]
    assert user_client.put("/auth/notifications", json={"urls": urls}).status_code == 422
    assert user_client.put("/auth/notifications", json={"events": ["lunch"]}).status_code == 422


def test_test_message(user_client, hook):
    assert user_client.post("/auth/notifications/test").status_code == 409
    user_client.put("/auth/notifications", json={"urls": [hook.at("broken"), hook.at("bob") + "?:who=bob"]})
    r = user_client.post("/auth/notifications/test")
    assert r.status_code == 502 and r.json()["detail"] == "Couldn't send to URL 1 (JSON)"
    (path, body), = hook.got  # the working one still got it
    assert (path, body["title"], body["type"], body["who"]) == ("/bob", "Print queue test", "info", "bob")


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
    conn.execute("ALTER TABLE users DROP COLUMN notify_urls")
    conn.execute("ALTER TABLE users DROP COLUMN notify_events")
    users_db.migrate(conn)
    u = users_db.get_user(admin_client.user["id"])
    assert u["notify_urls"] == [] and u["notify_events"] == ["finished"]
