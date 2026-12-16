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
    assert all(can[p] for p in access.PERMISSIONS)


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
