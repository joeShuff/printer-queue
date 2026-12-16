"""Export a backup zip and import it into a fresh install (Docker -> HA add-on)."""
import io
import os
import time
import zipfile
from pathlib import Path

import pytest

from app import backup, db
from app.config import settings

from .conftest import add_job, make_client, make_old_database


def _job_with_files(owner_id, folder="/data/uploads"):
    """A job whose files sit in UPLOAD_DIR but whose stored paths say `folder`, like a Docker install's."""
    job = add_job(owner_id)
    up = Path(settings.UPLOAD_DIR)
    up.mkdir(parents=True, exist_ok=True)
    (up / f"{job['id']}.body").write_bytes(b"raw body")
    (up / f"{job['id']}.gcode.3mf").write_bytes(b"3mf bytes")
    db.set_body_path(job["id"], f"{folder}/{job['id']}.body")
    db.set_gcode_path(job["id"], f"{folder}/{job['id']}.gcode.3mf")
    return job


def _move_to(tmp_path, monkeypatch, name):
    """Point the app at a new, empty data dir: the 'other install'."""
    new = tmp_path / name
    monkeypatch.setattr(settings, "DATA_DIR", str(new))
    monkeypatch.setattr(settings, "DB_PATH", str(new / "queue.db"))
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(new / "uploads"))
    db._conn.close()
    db._conn = None
    return new


def _export(client):
    """Start an export, wait for the background job, and download it."""
    r = client.post("/admin/exports")
    assert r.status_code == 202, r.text
    export_id = r.json()["export"]["id"]
    for _ in range(200):
        e = next(x for x in client.get("/admin/exports").json()["exports"] if x["id"] == export_id)
        if e["status"] != "running":
            break
        time.sleep(0.02)
    assert e["status"] == "ready", e
    r = client.get(f"/admin/exports/{export_id}/download")
    assert r.status_code == 200
    return r.content, e


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_export_holds_database_and_uploads(admin_client):
    job = _job_with_files(admin_client.user["id"])
    content, e = _export(admin_client)
    names = set(zipfile.ZipFile(io.BytesIO(content)).namelist())
    assert names == {"queue.db", f"uploads/{job['id']}.body", f"uploads/{job['id']}.gcode.3mf"}
    assert e["created_by"] == "admin"
    assert e["files_done"] == e["files_total"] == 2
    assert e["size"] == len(content)
    assert e["filename"].startswith("printer-queue-backup-")
    assert 6.9 * 86400 < e["expires_at"] - e["finished_at"] <= 7 * 86400
    # only the finished zip is left in exports/
    assert [p.name for p in backup.exports_dir().iterdir()] == [f"{e['id']}.zip"]


def test_exports_are_admin_only(user_client):
    assert user_client.post("/admin/exports").status_code == 403
    assert user_client.get("/admin/exports").status_code == 403
    assert user_client.get("/admin/exports/1/download").status_code == 403
    assert user_client.delete("/admin/exports/1").status_code == 403
    assert make_client().post("/admin/exports").status_code == 401


def test_one_export_at_a_time(admin_client):
    now = time.time()
    db.get_conn().execute(
        "INSERT INTO exports (status, created_at, heartbeat_at) VALUES ('running', ?, ?)", (now, now)
    )
    r = admin_client.post("/admin/exports")
    assert r.status_code == 409


def test_old_exports_expire_but_stay_listed(admin_client):
    _, e = _export(admin_client)
    zip_path = backup.exports_dir() / f"{e['id']}.zip"
    db.get_conn().execute("UPDATE exports SET expires_at = ? WHERE id = ?", (time.time() - 1, e["id"]))
    listed = admin_client.get("/admin/exports").json()
    assert listed["retention_days"] == 7
    assert listed["exports"][0]["status"] == "expired"
    assert not zip_path.exists()
    assert admin_client.get(f"/admin/exports/{e['id']}/download").status_code == 410


def test_delete_export_keeps_history(admin_client):
    _, e = _export(admin_client)
    r = admin_client.delete(f"/admin/exports/{e['id']}")
    assert r.status_code == 200
    assert r.json()["export"]["status"] == "deleted"
    assert not (backup.exports_dir() / f"{e['id']}.zip").exists()
    assert admin_client.get("/admin/exports").json()["exports"][0]["status"] == "deleted"
    assert admin_client.get(f"/admin/exports/{e['id']}/download").status_code == 410
    assert admin_client.delete("/admin/exports/999").status_code == 404


def test_export_left_running_by_a_restart_fails(admin_client):
    old = time.time() - backup.STALE_AFTER - 5
    db.get_conn().execute(
        "INSERT INTO exports (status, created_at, heartbeat_at) VALUES ('running', ?, ?)", (old, old)
    )
    e = admin_client.get("/admin/exports").json()["exports"][0]
    assert e["status"] == "failed"
    assert "restart" in e["error"]
    # and a new one can start
    _export(admin_client)


def test_failed_export_is_reported(admin_client, monkeypatch):
    def boom(*a, **k):
        raise OSError("No space left on device")
    monkeypatch.setattr(backup, "build_export", boom)
    export_id = admin_client.post("/admin/exports").json()["export"]["id"]
    for _ in range(100):
        e = admin_client.get("/admin/exports").json()["exports"][0]
        if e["status"] != "running":
            break
        time.sleep(0.02)
    assert e["id"] == export_id
    assert e["status"] == "failed"
    assert "No space left" in e["error"]


def test_round_trip_into_fresh_install(admin_client, tmp_path, monkeypatch):
    job = _job_with_files(admin_client.user["id"])
    backup_zip, _ = _export(admin_client)

    _move_to(tmp_path, monkeypatch, "addon")
    fresh = make_client()
    assert fresh.get("/auth/state").json()["needs_setup"] is True
    r = fresh.post("/admin/import", content=backup_zip, headers={"content-type": "application/zip"})
    assert r.status_code == 200, r.text
    assert r.json() == {"restored": True, "jobs": 1, "files": 2, "users": 1}

    # Same login works, and the job points at its files in the new folder.
    assert fresh.post("/auth/login", json={"username": "admin", "password": "adminpass1"}).status_code == 200
    row = db.get_job(job["id"])
    assert row["body_path"] == f"{settings.UPLOAD_DIR}/{job['id']}.body"
    assert Path(row["body_path"]).read_bytes() == b"raw body"
    assert row["body_path"] in db.active_file_paths()
    # The backup's own export row points at a zip on the old install.
    assert [e["status"] for e in fresh.get("/admin/exports").json()["exports"]] == ["expired"]


def test_import_replaces_existing_data(admin_client, tmp_path, monkeypatch):
    backup_zip, done = _export(admin_client)  # admin, no jobs
    _job_with_files(admin_client.user["id"])
    stray = Path(settings.UPLOAD_DIR) / "stray.body"
    stray.write_bytes(b"x")
    r = admin_client.post("/admin/import", content=backup_zip)
    assert r.status_code == 200, r.text
    assert r.json()["jobs"] == 0
    assert not stray.exists()
    # this install's zips went with its data
    assert not (backup.exports_dir() / f"{done['id']}.zip").exists()


def test_import_needs_admin_once_set_up(user_client):
    backup = _zip({"queue.db": b""})
    assert user_client.post("/admin/import", content=backup).status_code == 403
    assert make_client().post("/admin/import", content=backup).status_code == 401


def test_import_old_pre_users_database(client, tmp_path):
    src = tmp_path / "old.db"
    make_old_database(src)
    r = client.post("/admin/import", content=_zip({"queue.db": src.read_bytes()}))
    assert r.status_code == 200, r.text
    assert r.json()["jobs"] == 2 and r.json()["users"] == 0
    # Setup then claims the imported jobs, as with an upgrade in place.
    assert client.post("/auth/setup", json={"username": "admin", "password": "adminpass1"}).status_code == 200
    assert len(client.get("/queue").json()["jobs"]) == 2


@pytest.mark.parametrize("entries,message", [
    ({"uploads/1.body": b"x"}, "no queue.db"),
    ({"queue.db": b"not a database at all"}, "valid database"),
    ({"queue.db": b"", "../evil": b"x"}, "Unexpected file"),
    ({"queue.db": b"", "uploads/../../evil": b"x"}, "Unexpected file"),
    ({"queue.db": b"", "uploads/sub/x": b"x"}, "Unexpected file"),
])
def test_import_rejects_bad_zips(admin_client, entries, message):
    r = admin_client.post("/admin/import", content=_zip(entries))
    assert r.status_code == 400
    assert message in r.json()["detail"]
    # nothing was replaced
    assert admin_client.get("/auth/me").status_code == 200


def test_import_rejects_non_zip(client):
    r = client.post("/admin/import", content=b"hello")
    assert r.status_code == 400
    assert "isn't a zip" in r.json()["detail"]


def test_other_process_sees_swapped_database(data_dir):
    """The add-on runs two server processes; one importing must not leave the other on the old file."""
    add_job(owner_id=None)
    first = db.get_conn()
    other = data_dir / "other.db"
    make_old_database(other)  # two jobs
    os.replace(other, settings.DB_PATH)
    second = db.get_conn()
    assert second is not first
    assert second.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
