"""Export a backup zip and import it into a fresh install (Docker -> HA add-on)."""
import io
import os
import zipfile
from pathlib import Path

import pytest

from app import db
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


def _zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_export_holds_database_and_uploads(admin_client):
    job = _job_with_files(admin_client.user["id"])
    r = admin_client.get("/admin/export")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert "printer-queue-backup-" in r.headers["content-disposition"]
    names = set(zipfile.ZipFile(io.BytesIO(r.content)).namelist())
    assert names == {"queue.db", f"uploads/{job['id']}.body", f"uploads/{job['id']}.gcode.3mf"}
    # the temp zip is cleaned up
    assert not list(Path(settings.DATA_DIR).glob("*.zip"))


def test_export_is_admin_only(user_client):
    assert user_client.get("/admin/export").status_code == 403
    assert make_client().get("/admin/export").status_code == 401


def test_round_trip_into_fresh_install(admin_client, tmp_path, monkeypatch):
    job = _job_with_files(admin_client.user["id"])
    backup = admin_client.get("/admin/export").content

    _move_to(tmp_path, monkeypatch, "addon")
    fresh = make_client()
    assert fresh.get("/auth/state").json()["needs_setup"] is True
    r = fresh.post("/admin/import", content=backup, headers={"content-type": "application/zip"})
    assert r.status_code == 200, r.text
    assert r.json() == {"restored": True, "jobs": 1, "files": 2, "users": 1}

    # Same login works, and the job points at its files in the new folder.
    assert fresh.post("/auth/login", json={"username": "admin", "password": "adminpass1"}).status_code == 200
    row = db.get_job(job["id"])
    assert row["body_path"] == f"{settings.UPLOAD_DIR}/{job['id']}.body"
    assert Path(row["body_path"]).read_bytes() == b"raw body"
    assert row["body_path"] in db.active_file_paths()


def test_import_replaces_existing_data(admin_client, tmp_path, monkeypatch):
    backup = admin_client.get("/admin/export").content  # admin, no jobs
    _job_with_files(admin_client.user["id"])
    stray = Path(settings.UPLOAD_DIR) / "stray.body"
    stray.write_bytes(b"x")
    r = admin_client.post("/admin/import", content=backup)
    assert r.status_code == 200, r.text
    assert r.json()["jobs"] == 0
    assert not stray.exists()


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
