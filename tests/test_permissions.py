"""Permissions an admin grants a regular user (access.PERMISSIONS)."""
import sqlite3

from app import access, users_db
from app.config import settings

from .conftest import add_job, make_client
from .test_users import _printing, printer  # noqa: F401  (fixture)

CANCEL = {"cmd": "jobCtl_cmd", "args": {"action": "cancel"}}
CLEAR_BED = {"cmd": "stateCtrl_cmd", "args": {"action": "setClearPlatform"}}


def _grant(admin_client, user_client, *perms):
    r = admin_client.patch(f"/admin/users/{user_client.user['id']}", json={"permissions": list(perms)})
    assert r.status_code == 200, r.text
    return r.json()["user"]


def test_admin_lists_grantable_permissions(admin_client, user_client):
    names = [p["name"] for p in admin_client.get("/admin/permissions").json()["permissions"]]
    assert names == list(access.PERMISSIONS)
    assert user_client.get("/admin/permissions").status_code == 403


def test_grant_shows_in_user_list_and_me(admin_client, user_client):
    user = _grant(admin_client, user_client, "change_filament", "clear_bed")
    assert user["permissions"] == ["clear_bed", "change_filament"]  # PERMISSIONS order
    listed = next(u for u in admin_client.get("/admin/users").json()["users"] if u["id"] == user["id"])
    assert listed["permissions"] == ["clear_bed", "change_filament"]
    can = user_client.get("/auth/me").json()["can"]
    assert can["clear_bed"] and can["change_filament"]
    assert not can["set_temperature"] and not can["manage_users"]


def test_admins_have_every_permission(admin_client):
    can = admin_client.get("/auth/me").json()["can"]
    assert all(can[p] for p in access.PERMISSIONS if p != access.SEE_OTHER_PRINTS)
    # Seeing other users' prints is a setting for admins, off by default.
    assert can[access.SEE_OTHER_PRINTS] is False
    admin_client.put("/admin/settings", json={"admins_see_other_prints": True})
    assert admin_client.get("/auth/me").json()["can"][access.SEE_OTHER_PRINTS] is True


def test_unknown_permission_is_refused(admin_client, user_client):
    r = admin_client.patch(f"/admin/users/{user_client.user['id']}", json={"permissions": ["fly"]})
    assert r.status_code == 422


def test_only_admins_grant(admin_client, user_client):
    r = user_client.patch(f"/admin/users/{user_client.user['id']}", json={"permissions": ["clear_bed"]})
    assert r.status_code == 403


def test_revoking_takes_effect(admin_client, user_client, printer):
    _grant(admin_client, user_client, "set_temperature")
    _grant(admin_client, user_client)
    assert user_client.post("/printer/temperature", json={"bed_temp": 50}).status_code == 403


def test_temperature_and_filament_need_their_permission(admin_client, user_client, printer):
    temp = {"bed_temp": 50}
    load = {"slot": 1, "action": "load"}
    assert user_client.post("/printer/temperature", json=temp).status_code == 403
    assert user_client.post("/printer/filaments/action", json=load).status_code == 403

    _grant(admin_client, user_client, "set_temperature")
    assert user_client.post("/printer/temperature", json=temp).status_code != 403
    assert user_client.post("/printer/filaments/action", json=load).status_code == 403

    _grant(admin_client, user_client, "change_filament")
    assert user_client.post("/printer/temperature", json=temp).status_code == 403
    assert user_client.post("/printer/filaments/action", json=load).status_code != 403


def test_clear_bed_after_someone_elses_print(admin_client, user_client, printer):
    _printing(add_job(admin_client.user["id"]), printer)
    assert user_client.post("/printer/control", json=CLEAR_BED).status_code == 403

    _grant(admin_client, user_client, "clear_bed")
    assert user_client.post("/printer/control", json=CLEAR_BED).status_code == 200
    # clear_bed doesn't let them stop the print.
    assert user_client.post("/printer/control", json=CANCEL).status_code == 403
    assert user_client.post("/printer/control", json={"cmd": "stateCtrl_cmd", "args": {"action": "other"}}).status_code == 403


def test_control_prints(admin_client, user_client, printer):
    _printing(add_job(admin_client.user["id"], "secret.gcode.3mf"), printer)
    assert user_client.get("/queue/status").json()["printer"]["can_control_print"] is False

    _grant(admin_client, user_client, "control_prints")
    p = user_client.get("/queue/status").json()["printer"]
    assert p["can_control_print"] is True
    assert p["file"] == "Another user's print"  # still can't see what it is
    assert user_client.post("/printer/control", json=CANCEL).status_code == 200
    assert user_client.post("/printer/control", json=CLEAR_BED).status_code == 403


def test_jump_queue(admin_client, user_client, printer):
    add_job(admin_client.user["id"])
    mine = add_job(user_client.user["id"])
    r = user_client.post(f"/queue/{mine['id']}/send")
    assert r.status_code == 409 and "ahead" in r.json()["detail"]

    _grant(admin_client, user_client, "jump_queue")
    r = user_client.post(f"/queue/{mine['id']}/send")
    # Past the queue check; still refused while the printer is busy.
    assert r.status_code == 409 and "busy" in r.json()["detail"]


def test_slicer_code_carries_permissions(admin_client, user_client, printer):
    _printing(add_job(admin_client.user["id"]), printer)
    code = user_client.get("/auth/me").json()["slicer_code"]

    def slicer_control(cmd):
        body = {"serialNumber": settings.PRINTER_SERIAL, "checkCode": code, "payload": cmd}
        return make_client().post("/control", json=body).json()

    assert slicer_control(CLEAR_BED)["code"] == 1
    _grant(admin_client, user_client, "clear_bed")
    assert slicer_control(CLEAR_BED)["code"] == 0


def test_permissions_column_added_to_existing_database(data_dir, admin_client):
    # Simulate a database from before permissions existed.
    conn = sqlite3.connect(settings.DB_PATH)
    conn.execute("ALTER TABLE users DROP COLUMN permissions")
    conn.commit()
    conn.close()
    users_db.migrate(sqlite3.connect(settings.DB_PATH))
    user = users_db.get_user(admin_client.user["id"])
    assert user["permissions"] == []


LIGHT_ON = {"cmd": "lightControl_cmd", "args": {"status": "open"}}


def test_see_other_prints(admin_client, user_client, printer):
    _printing(add_job(admin_client.user["id"], "secret.gcode.3mf"), printer)
    p = user_client.get("/queue/status").json()["printer"]
    assert p["print_hidden"] is True and "owner" not in p

    _grant(admin_client, user_client, "see_other_prints")
    p = user_client.get("/queue/status").json()["printer"]
    assert p["file"] == "secret.gcode.3mf" and p["owner"] == "admin"
    assert p["print_hidden"] is False and p["is_own_print"] is False
    assert user_client.get("/printer/thumbnail").status_code != 403


def test_camera_and_light(admin_client, user_client, printer, monkeypatch):
    _printing(add_job(admin_client.user["id"]), printer)
    assert user_client.get("/printer/stream").status_code == 403
    assert user_client.post("/printer/control", json=LIGHT_ON).status_code == 403

    _grant(admin_client, user_client, "view_camera", "light")
    p = user_client.get("/queue/status").json()["printer"]
    assert p["has_camera"] is True and p["can_light"] is True
    assert user_client.post("/printer/control", json=LIGHT_ON).status_code == 200
    # Past the permission check; stop before opening a real stream.
    from fastapi import HTTPException
    from app import main

    def no_relay():
        raise HTTPException(status_code=418)
    monkeypatch.setattr(main, "_stream_clients", set())
    monkeypatch.setattr(main, "_ensure_relay_running", no_relay)
    assert user_client.get("/printer/stream").status_code == 418


def _fake_relay(monkeypatch, before_frames=lambda: None):
    """A camera relay that hands each viewer two frames, then ends."""
    from app import main
    clients = set()
    monkeypatch.setattr(main, "_stream_clients", clients)
    monkeypatch.setattr(main, "_CAMERA_RECHECK_SECONDS", 0)
    monkeypatch.setattr(main, "_CLIENT_FRAME_BACKLOG", 10)

    def relay():
        before_frames()
        for q in clients:
            for chunk in (b"frame1", b"frame2", None):
                q.put_nowait(chunk)
    monkeypatch.setattr(main, "_ensure_relay_running", relay)


def test_open_stream_keeps_running_while_allowed(admin_client, user_client, printer, monkeypatch):
    _printing(add_job(admin_client.user["id"]), printer)
    _grant(admin_client, user_client, "view_camera")
    _fake_relay(monkeypatch)
    from app import camera
    r = user_client.get("/printer/stream")
    assert r.headers["content-type"] == camera.CONTENT_TYPE
    assert r.content == camera.part(b"frame1") + camera.part(b"frame2")


def test_ui_stream_is_octet_stream(admin_client, user_client, printer, monkeypatch):
    """The web UI reads ?parts=1 with fetch, which survives HA ingress."""
    from app import camera
    _printing(add_job(admin_client.user["id"]), printer)
    _grant(admin_client, user_client, "view_camera")
    _fake_relay(monkeypatch)
    r = user_client.get("/printer/stream?parts=1")
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.content == camera.part(b"frame1") + camera.part(b"frame2")


def test_open_stream_stops_when_camera_is_revoked(admin_client, user_client, printer, monkeypatch):
    _printing(add_job(admin_client.user["id"]), printer)
    _grant(admin_client, user_client, "view_camera")
    _fake_relay(monkeypatch, lambda: users_db.update_user(user_client.user["id"], permissions=[]))
    assert user_client.get("/printer/stream").content == b""


def test_owners_raw_commands_follow_permissions(admin_client, user_client, printer):
    """Owning the print doesn't let a user skip set_temperature or change_filament with raw commands."""
    _printing(add_job(user_client.user["id"]), printer)
    temp = {"cmd": "temperatureCtl_cmd", "args": {"platform": 110}}
    ifs = {"cmd": "msConfig_cmd", "args": {"slot": 1}}
    assert user_client.post("/printer/control", json=temp).status_code == 403
    assert user_client.post("/printer/control", json=ifs).status_code == 403
    _grant(admin_client, user_client, "set_temperature", "change_filament")
    assert user_client.post("/printer/control", json=temp).status_code == 200
    assert user_client.post("/printer/control", json=ifs).status_code == 200


def test_malformed_slicer_command_is_refused_not_500(user_client, printer):
    code = user_client.get("/auth/me").json()["slicer_code"]
    body = {"serialNumber": settings.PRINTER_SERIAL, "checkCode": code,
            "payload": {"cmd": "stateCtrl_cmd", "args": "setClearPlatform"}}
    r = make_client().post("/control", json=body)
    assert r.status_code == 200 and r.json()["code"] == 1


def test_status_carries_live_capabilities(admin_client, user_client, printer):
    assert user_client.get("/queue/status").json()["can"]["set_temperature"] is False
    _grant(admin_client, user_client, "set_temperature")
    assert user_client.get("/queue/status").json()["can"]["set_temperature"] is True


def test_slicer_detail_hides_camera_url(admin_client, user_client, printer):
    _printing(add_job(admin_client.user["id"]), printer)
    code = user_client.get("/auth/me").json()["slicer_code"]
    body = {"serialNumber": settings.PRINTER_SERIAL, "checkCode": code}
    assert make_client().post("/detail", json=body).json()["detail"]["cameraStreamUrl"] == ""
    _grant(admin_client, user_client, "view_camera")
    assert make_client().post("/detail", json=body).json()["detail"]["cameraStreamUrl"] == "http://printer/cam"


def _upload(code, name):
    return make_client().post(
        "/uploadGcode",
        headers={"serialnumber": settings.PRINTER_SERIAL, "checkcode": code},
        files={"gcodeFile": (name, b"G1 X0", "application/octet-stream")},
    ).json()


def test_upload_limit(admin_client, user_client):
    uid = user_client.user["id"]
    assert user_client.get("/auth/me").json()["upload_limit"] == -1
    r = admin_client.patch(f"/admin/users/{uid}", json={"upload_limit": 1})
    assert r.json()["user"]["upload_limit"] == 1
    code = user_client.get("/auth/me").json()["slicer_code"]

    assert _upload(code, "a.gcode.3mf")["code"] == 0
    refused = _upload(code, "b.gcode.3mf")
    assert refused["code"] == 1 and "limit" in refused["message"].lower()
    assert len(user_client.get("/queue").json()["jobs"]) == 1

    admin_client.patch(f"/admin/users/{uid}", json={"upload_limit": -1})
    assert _upload(code, "b.gcode.3mf")["code"] == 0
    assert admin_client.patch(f"/admin/users/{uid}", json={"upload_limit": -2}).status_code == 422


def test_admins_have_no_upload_limit(admin_client):
    users_db.update_user(admin_client.user["id"], upload_limit=0)
    own_code = admin_client.get("/auth/me").json()["slicer_code"]
    assert _upload(own_code, "x.gcode.3mf")["code"] == 0


def test_requeue_respects_upload_limit(admin_client, user_client):
    from app import db
    uid = user_client.user["id"]
    old = add_job(uid, "old.gcode.3mf")
    db.set_status(old["id"], "sent")
    queued = add_job(uid, "queued.gcode.3mf")
    admin_client.patch(f"/admin/users/{uid}", json={"upload_limit": 1})
    r = user_client.post(f"/queue/{old['id']}/requeue")
    assert r.status_code == 409 and "limit" in r.json()["detail"].lower()
    # Requeueing a job that's already queued doesn't add one, so it's fine.
    assert user_client.post(f"/queue/{queued['id']}/requeue").status_code == 200


def test_users_always_see_their_own_history(admin_client, user_client):
    sent = add_job(user_client.user["id"], "sent.gcode.3mf")
    removed = add_job(user_client.user["id"], "removed.gcode.3mf")
    add_job(admin_client.user["id"], "not-mine.gcode.3mf")
    from app import db
    db.set_status(sent["id"], "sent")
    user_client.delete(f"/queue/{removed['id']}")
    jobs = {j["filename"]: j["status"] for j in user_client.get("/queue?include_deleted=true").json()["jobs"]}
    assert jobs == {"sent.gcode.3mf": "sent", "removed.gcode.3mf": "deleted"}
