import pytest

from app import db, printer_link, users_db
from app.config import settings

from .conftest import add_job, make_client, make_old_database


# -- Setup and login ---------------------------------------------------------

def test_everything_needs_login_except_public_paths(client):
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200
    assert client.get("/auth/state").json()["needs_setup"] is True
    for path in ("/queue", "/queue/status", "/server/info", "/docs", "/openapi.json", "/printer/stream"):
        assert client.get(path).status_code == 401, path
    assert client.post("/queue/next").status_code == 401


def test_setup_runs_once(client):
    r = client.post("/auth/setup", json={"username": "admin", "password": "adminpass1"})
    assert r.status_code == 200
    assert r.json()["user"]["is_admin"] is True
    assert client.get("/queue").status_code == 200  # logged in by the cookie
    again = make_client().post("/auth/setup", json={"username": "evil", "password": "evilpass1"})
    assert again.status_code == 409


def test_setup_validates_input(client):
    assert client.post("/auth/setup", json={"username": "a", "password": "longenough"}).status_code == 422
    assert client.post("/auth/setup", json={"username": "admin", "password": "short"}).status_code == 422


def test_existing_jobs_go_to_the_admin(data_dir):
    make_old_database(data_dir / "queue.db")
    c = make_client()
    assert c.post("/auth/setup", json={"username": "admin", "password": "adminpass1"}).status_code == 200
    jobs = c.get("/queue").json()["jobs"]
    assert {j["filename"] for j in jobs} == {"old1.gcode.3mf", "old2.gcode.3mf"}
    assert all(j["owner_username"] == "admin" for j in jobs)


def test_login_logout_and_wrong_password(admin_client):
    c = make_client()
    assert c.post("/auth/login", json={"username": "admin", "password": "nope-nope"}).status_code == 401
    assert c.post("/auth/login", json={"username": "ADMIN", "password": "adminpass1"}).status_code == 200
    assert c.get("/auth/me").json()["username"] == "admin"
    c.post("/auth/logout")
    assert c.get("/auth/me").status_code == 401


def test_login_rate_limit(admin_client):
    c = make_client()
    for _ in range(10):
        c.post("/auth/login", json={"username": "admin", "password": "wrongpass"})
    r = c.post("/auth/login", json={"username": "admin", "password": "adminpass1"})
    assert r.status_code == 429


# -- Signups -----------------------------------------------------------------

def test_signups_are_off_by_default(admin_client):
    r = make_client().post("/auth/register", json={"username": "bob", "password": "bobpass12"})
    assert r.status_code == 403
    admin_client.put("/admin/settings", json={"allow_signups": True})
    r = make_client().post("/auth/register", json={"username": "bob", "password": "bobpass12"})
    assert r.status_code == 200
    assert r.json()["user"]["is_admin"] is False
    r = make_client().post("/auth/register", json={"username": "Bob", "password": "bobpass12"})
    assert r.status_code == 409


def test_only_admins_change_settings(user_client):
    assert user_client.put("/admin/settings", json={"allow_signups": False}).status_code == 403
    assert user_client.get("/admin/users").status_code == 403


# -- Per-user queues ---------------------------------------------------------

def test_users_only_see_and_touch_their_own_jobs(admin_client, user_client):
    a = add_job(admin_client.user["id"], "admin.gcode.3mf")
    b = add_job(user_client.user["id"], "bob.gcode.3mf")

    assert [j["id"] for j in user_client.get("/queue").json()["jobs"]] == [b["id"]]
    assert {j["id"] for j in admin_client.get("/queue").json()["jobs"]} == {a["id"], b["id"]}

    assert user_client.get(f"/queue/{a['id']}/thumbnail").status_code == 404
    assert user_client.delete(f"/queue/{a['id']}").status_code == 404
    assert user_client.post(f"/queue/{a['id']}/requeue").status_code == 404
    assert user_client.post(f"/queue/{a['id']}/send").status_code == 404
    assert user_client.post(f"/queue/{a['id']}/mappings", json={"material_mappings": []}).status_code == 404
    assert db.get_job(a["id"])["status"] == "queued"

    assert user_client.delete(f"/queue/{b['id']}").status_code == 200


def test_clear_only_clears_your_own(admin_client, user_client):
    a = add_job(admin_client.user["id"])
    b = add_job(user_client.user["id"])
    assert user_client.post("/queue/clear?all=true").status_code == 403
    assert user_client.post("/queue/clear").json()["cleared"] == 1
    assert db.get_job(a["id"])["status"] == "queued"
    assert db.get_job(b["id"])["status"] == "deleted"


def test_user_reorder_keeps_other_users_in_place(admin_client, user_client):
    admin_id, bob_id = admin_client.user["id"], user_client.user["id"]
    a1, b1, a2, b2 = add_job(admin_id), add_job(bob_id), add_job(admin_id), add_job(bob_id)
    # Bob swaps his two jobs.
    assert user_client.post("/queue/reorder", json={"order": [b2["id"], b1["id"], a1["id"]]}).status_code == 200
    order = [j["id"] for j in db.list_jobs(status="queued")]
    assert order == [a1["id"], b2["id"], a2["id"], b1["id"]]
    # The admin can reorder everything.
    admin_client.post("/queue/reorder", json={"order": [b1["id"], a2["id"], b2["id"], a1["id"]]})
    assert [j["id"] for j in db.list_jobs(status="queued")] == [b1["id"], a2["id"], b2["id"], a1["id"]]


def test_status_hides_other_users_next_job(admin_client, user_client):
    add_job(admin_client.user["id"])
    assert user_client.get("/queue/status").json()["next_job"] is None
    assert admin_client.get("/queue/status").json()["next_job"] is not None


def test_admin_only_endpoints(user_client):
    assert user_client.post("/queue/next").status_code == 403
    assert user_client.post("/queue/cleanup").status_code == 403
    assert user_client.get("/printer/detail").status_code == 403
    assert user_client.post("/printer/temperature", json={"bed_temp": 50}).status_code == 403
    assert user_client.post("/printer/filaments/action", json={"slot": 1, "action": "load"}).status_code == 403


def test_regular_user_cannot_jump_the_queue(admin_client, user_client):
    add_job(admin_client.user["id"])
    b = add_job(user_client.user["id"])
    r = user_client.post(f"/queue/{b['id']}/send")
    assert r.status_code == 409


# -- Slicer codes -----------------------------------------------------------

def _upload(client, code, name="model.gcode.3mf"):
    return client.post(
        "/uploadGcode",
        headers={"serialnumber": settings.PRINTER_SERIAL, "checkcode": code},
        files={"gcodeFile": (name, b"G1 X0", "application/octet-stream")},
    )


def test_uploads_go_to_the_code_owner(admin_client, user_client):
    bob_code = user_client.get("/auth/me").json()["slicer_code"]
    assert user_client.get("/server/info").json()["proxy"]["check_code"] == bob_code
    assert "printer" not in user_client.get("/server/info").json()

    assert _upload(make_client(), bob_code, "bob.gcode.3mf").json()["code"] == 0
    assert _upload(make_client(), settings.PRINTER_CHECK_CODE, "admin.gcode.3mf").json()["code"] == 0
    assert _upload(make_client(), "00000000").json()["code"] == 1

    owners = {j["filename"]: j["owner_username"] for j in db.list_jobs()}
    assert owners == {"bob.gcode.3mf": "bob", "admin.gcode.3mf": "admin"}


def test_uploads_before_setup_are_claimed_by_admin(client):
    assert _upload(client, settings.PRINTER_CHECK_CODE).json()["code"] == 0
    assert db.list_jobs()[0]["owner_id"] is None
    client.post("/auth/setup", json={"username": "admin", "password": "adminpass1"})
    assert client.get("/queue").json()["jobs"][0]["owner_username"] == "admin"


def test_regenerated_code_replaces_old_one(user_client):
    old = user_client.get("/auth/me").json()["slicer_code"]
    new = user_client.post("/auth/slicer-code").json()["slicer_code"]
    assert new != old
    assert _upload(make_client(), old).json()["code"] == 1
    assert _upload(make_client(), new).json()["code"] == 0


def test_disabled_user_is_locked_out(admin_client, user_client):
    code = user_client.get("/auth/me").json()["slicer_code"]
    admin_client.patch(f"/admin/users/{user_client.user['id']}", json={"disabled": True})
    assert user_client.get("/queue").status_code == 401
    assert _upload(make_client(), code).json()["code"] == 1


# -- API tokens --------------------------------------------------------------

def test_api_token_acts_as_its_owner(admin_client, user_client):
    token = admin_client.post("/auth/tokens", json={"name": "HA"}).json()["token"]
    c = make_client()
    assert c.get("/queue", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    # Empty queue, but authorised: 409 rather than 401/403.
    assert c.post("/queue/next", headers={"Authorization": f"Bearer {token}"}).status_code == 409
    tid = admin_client.get("/auth/tokens").json()["tokens"][0]["id"]
    admin_client.delete(f"/auth/tokens/{tid}")
    assert c.get("/queue", headers={"Authorization": f"Bearer {token}"}).status_code == 401


# -- Admin user management --------------------------------------------------

def test_last_admin_is_protected(admin_client, user_client):
    me = admin_client.user["id"]
    assert admin_client.patch(f"/admin/users/{me}", json={"is_admin": False}).status_code == 409
    assert admin_client.delete(f"/admin/users/{me}").status_code == 409
    assert admin_client.patch(f"/admin/users/{user_client.user['id']}", json={"is_admin": True}).status_code == 200


def test_deleting_a_user_removes_queued_jobs_but_keeps_history(admin_client, user_client):
    bob = user_client.user["id"]
    queued = add_job(bob)
    sent = add_job(bob)
    db.set_status(sent["id"], "sent")
    assert admin_client.delete(f"/admin/users/{bob}").status_code == 200
    assert db.get_job(queued["id"])["status"] == "deleted"
    kept = db.get_job(sent["id"])
    assert kept["status"] == "sent" and kept["owner_username"] is None
    # Not re-claimed by the admin on the next boot.
    db._conn.close(); db._conn = None
    assert db.get_job(sent["id"])["owner_id"] == bob


def test_admin_password_reset(admin_client, user_client):
    admin_client.patch(f"/admin/users/{user_client.user['id']}", json={"password": "newpass123"})
    assert user_client.get("/queue").status_code == 401
    assert make_client().post("/auth/login", json={"username": "bob", "password": "newpass123"}).status_code == 200


# -- Hiding another user's current print ------------------------------------

@pytest.fixture
def printer(monkeypatch):
    """A fake printer whose /detail reports `printer.file` as printing."""
    state = {"file": "", "calls": []}

    async def fake_proxy(path, body):
        state["calls"].append((path, body))
        if path == "/detail":
            return {"code": 0, "detail": {
                "status": "printing", "printFileName": state["file"],
                "printFileThumbUrl": "http://printer/thumb" if state["file"] else "",
                "cameraStreamUrl": "http://printer/cam",
            }}
        return {"code": 0}

    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")
    return state


def _printing(job, printer):
    db.set_status(job["id"], "sent")
    users_db.set_setting("current_job_id", str(job["id"]))
    printer["file"] = job["filename"]


def test_other_users_print_is_redacted(admin_client, user_client, printer):
    job = add_job(admin_client.user["id"], "secret-gift.gcode.3mf")
    _printing(job, printer)

    bob = user_client.get("/queue/status").json()["printer"]
    assert bob["file"] == "Another user's print"
    assert bob["thumb_url"] == ""
    assert bob["is_own_print"] is False
    assert bob["has_camera"] is False
    assert bob["can_light"] is False
    assert user_client.get("/printer/thumbnail").status_code == 403
    assert user_client.post("/printer/control", json={"cmd": "jobCtl_cmd", "args": {"action": "cancel"}}).status_code == 403
    assert user_client.post("/printer/control", json={"cmd": "lightControl_cmd", "args": {"status": "open"}}).status_code == 403

    admin = admin_client.get("/queue/status").json()["printer"]
    assert admin["file"] == "secret-gift.gcode.3mf"
    assert admin["is_own_print"] is True


def test_own_print_is_visible(user_client, printer):
    job = add_job(user_client.user["id"], "mine.gcode.3mf")
    _printing(job, printer)
    p = user_client.get("/queue/status").json()["printer"]
    assert p["file"] == "mine.gcode.3mf" and p["is_own_print"] is True
    assert p["has_camera"] is True and p["can_light"] is True
    assert user_client.post("/printer/control", json={"cmd": "lightControl_cmd", "args": {"status": "open"}}).status_code == 200
    assert user_client.post("/printer/control", json={"cmd": "jobCtl_cmd", "args": {"action": "pause"}}).status_code == 200


def test_print_of_unknown_origin_is_hidden_from_users(user_client, printer):
    printer["file"] = "started-on-the-touchscreen.gcode"
    assert user_client.get("/queue/status").json()["printer"]["file"] == "Another user's print"


def test_slicer_detail_is_redacted_for_other_users(admin_client, user_client, printer):
    job = add_job(admin_client.user["id"], "secret.gcode.3mf")
    _printing(job, printer)
    code = user_client.get("/auth/me").json()["slicer_code"]
    r = make_client().post("/detail", json={"serialNumber": settings.PRINTER_SERIAL, "checkCode": code})
    assert r.json()["detail"]["printFileName"] == ""
    # The real printer credentials are sent on, never the user's code.
    assert printer["calls"][-1][1]["checkCode"] == settings.PRINTER_CHECK_CODE
    r = make_client().post("/detail", json={"serialNumber": settings.PRINTER_SERIAL, "checkCode": settings.PRINTER_CHECK_CODE})
    assert r.json()["detail"]["printFileName"] == "secret.gcode.3mf"
    r = make_client().post("/gcodeList", json={"serialNumber": settings.PRINTER_SERIAL, "checkCode": code})
    assert r.json()["code"] == 1


# -- Admins and other users' prints -----------------------------------------

def test_admin_sees_other_users_jobs_without_their_names(admin_client, user_client):
    mine = add_job(admin_client.user["id"], "admin.gcode.3mf")
    bobs = add_job(user_client.user["id"], "secret-gift.gcode.3mf")
    jobs = {j["id"]: j for j in admin_client.get("/queue").json()["jobs"]}

    assert jobs[mine["id"]]["filename"] == "admin.gcode.3mf" and jobs[mine["id"]]["hidden"] is False
    hidden = jobs[bobs["id"]]
    assert hidden["hidden"] is True
    assert hidden["filename"] == "Another user's print"
    assert hidden["owner_username"] == "bob"
    assert hidden["raw_headers"] is None and hidden["gcode_path"] is None
    assert "secret-gift" not in admin_client.get("/queue").text
    assert admin_client.get(f"/queue/{bobs['id']}/thumbnail").status_code == 403

    # Still a queue item the admin can manage.
    admin_client.post("/queue/reorder", json={"order": [bobs["id"], mine["id"]]})
    nxt = admin_client.get("/queue/status").json()["next_job"]
    assert nxt["id"] == bobs["id"] and nxt["filename"] == "Another user's print"
    r = admin_client.post(f"/queue/{bobs['id']}/mappings", json={"material_mappings": []})
    assert r.status_code == 200 and r.json()["job"]["hidden"] is True
    # Bob still sees his own job.
    assert user_client.get("/queue").json()["jobs"][0]["filename"] == "secret-gift.gcode.3mf"
    assert admin_client.delete(f"/queue/{bobs['id']}").status_code == 200


def test_setting_lets_admins_see_other_users_prints(admin_client, user_client, printer):
    assert admin_client.get("/admin/settings").json()["admins_see_other_prints"] is False
    bobs = add_job(user_client.user["id"], "secret-gift.gcode.3mf")
    _printing(bobs, printer)

    p = admin_client.get("/queue/status").json()["printer"]
    assert p["file"] == "Another user's print" and p["thumb_url"] == "" and p["print_hidden"] is True
    assert p["owner"] == "bob"
    # Hiding the name doesn't take the printer away from the admin.
    assert p["can_control_print"] is True and p["has_camera"] is True and p["can_light"] is True
    assert admin_client.get("/printer/thumbnail").status_code == 403
    assert admin_client.get("/auth/me").json()["can"]["see_other_prints"] is False

    r = admin_client.put("/admin/settings", json={"admins_see_other_prints": True})
    assert r.json()["admins_see_other_prints"] is True
    assert admin_client.get("/queue/status").json()["printer"]["file"] == "secret-gift.gcode.3mf"
    assert admin_client.get("/queue").json()["jobs"][0]["filename"] == "secret-gift.gcode.3mf"
    # Users still need the permission.
    assert user_client.put("/admin/settings", json={"admins_see_other_prints": False}).status_code == 403


def test_admin_sees_prints_started_on_the_printer(admin_client, printer):
    printer["file"] = "started-on-the-touchscreen.gcode"
    assert admin_client.get("/queue/status").json()["printer"]["file"] == "started-on-the-touchscreen.gcode"


def test_printer_check_code_in_slicer_hides_other_users_print(admin_client, user_client, printer):
    bobs = add_job(user_client.user["id"], "secret.gcode.3mf")
    _printing(bobs, printer)
    r = make_client().post("/detail", json={"serialNumber": settings.PRINTER_SERIAL, "checkCode": settings.PRINTER_CHECK_CODE})
    assert r.json()["detail"]["printFileName"] == ""
    bob_code = user_client.get("/auth/me").json()["slicer_code"]
    r = make_client().post("/detail", json={"serialNumber": settings.PRINTER_SERIAL, "checkCode": bob_code})
    assert r.json()["detail"]["printFileName"] == "secret.gcode.3mf"


# -- Review follow-ups -------------------------------------------------------

def test_admin_partial_reorder_never_shares_positions(admin_client):
    me = admin_client.user["id"]
    j1, j2, j3 = add_job(me), add_job(me), add_job(me)
    admin_client.post("/queue/reorder", json={"order": [j3["id"]]})
    jobs = db.list_jobs(status="queued")
    assert [j["id"] for j in jobs] == [j3["id"], j1["id"], j2["id"]]
    assert len({j["queue_position"] for j in jobs}) == 3


def test_me_lists_capabilities(admin_client, user_client):
    assert user_client.get("/auth/me").json()["can"]["send_next"] is False
    assert admin_client.get("/auth/me").json()["can"]["manage_users"] is True


def test_query_token_only_works_for_the_camera(admin_client):
    token = admin_client.post("/auth/tokens", json={"name": "VLC"}).json()["token"]
    c = make_client()
    assert c.get(f"/queue?token={token}").status_code == 401
    # The stream is behind login; with the token it gets past auth (503: no printer here).
    assert c.get(f"/printer/stream?token={token}").status_code == 503


def test_update_user_rejects_unknown_fields(admin_client):
    with pytest.raises(ValueError):
        users_db.update_user(admin_client.user["id"], is_superuser=True)


def test_disabled_admin_does_not_claim_jobs(admin_client, user_client):
    users_db.update_user(user_client.user["id"], is_admin=True)
    users_db.update_user(admin_client.user["id"], disabled=True)
    job = add_job(None)
    db._conn.close(); db._conn = None
    assert db.get_job(job["id"])["owner_id"] == user_client.user["id"]


def test_second_setup_is_refused_atomically(client):
    assert users_db.create_first_admin("a1", "x", "11111111") is not None
    assert users_db.create_first_admin("a2", "x", "22222222") is None
    assert users_db.count_users() == 1
