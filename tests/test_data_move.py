"""A DATA_DIR copied to another path (Docker -> HA add-on) keeps its jobs' files."""
from app import db
from app.config import settings

from .conftest import add_job


def test_moved_data_dir_rebases_file_paths(data_dir):
    job = add_job(owner_id=None)
    db.set_body_path(job["id"], f"/data/uploads/{job['id']}.body")
    db.set_gcode_path(job["id"], f"/data/uploads/{job['id']}.gcode.3mf")
    db._conn.close()
    db._conn = None

    row = db.get_conn().execute(
        "SELECT body_path, gcode_path FROM jobs WHERE id = ?", (job["id"],)
    ).fetchone()
    assert row["body_path"] == f"{settings.UPLOAD_DIR}/{job['id']}.body"
    assert row["gcode_path"] == f"{settings.UPLOAD_DIR}/{job['id']}.gcode.3mf"
    assert row["body_path"] in db.active_file_paths()


def test_empty_paths_left_alone(data_dir):
    job = add_job(owner_id=None)  # body_path "" and no gcode yet
    db._conn.close()
    db._conn = None
    row = db.get_conn().execute(
        "SELECT body_path, gcode_path FROM jobs WHERE id = ?", (job["id"],)
    ).fetchone()
    assert row["body_path"] == ""
    assert row["gcode_path"] is None
