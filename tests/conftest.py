import os
import sqlite3
import tempfile

import pytest

# Point the app at a throwaway data dir before it is imported.
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pq-test-"))
os.environ.setdefault("PRINTER_SERIAL", "SN123")
os.environ.setdefault("PRINTER_CHECK_CODE", "PRINTER1")

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, db, main  # noqa: E402
from app.config import settings  # noqa: E402


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """A fresh, empty database for each test."""
    monkeypatch.setattr(settings, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "queue.db"))
    monkeypatch.setattr(settings, "UPLOAD_DIR", str(tmp_path / "uploads"))
    if db._conn is not None:
        db._conn.close()
    db._conn = None
    auth._failures.clear()
    yield tmp_path
    if db._conn is not None:
        db._conn.close()
    db._conn = None


@pytest.fixture
def client(data_dir):
    return TestClient(main.app)


def make_client():
    return TestClient(main.app)


def add_job(owner_id, filename="part.gcode.3mf"):
    return db.add_job(
        raw_headers={}, body_path="", content_type="", filename=filename,
        file_size=10, tool_count=1, use_matl_station=False, leveling_before_print=False,
        printing_time=60, total_layers=10, material_mappings=[], owner_id=owner_id,
    )


@pytest.fixture
def admin_client(client):
    r = client.post("/auth/setup", json={"username": "admin", "password": "adminpass1"})
    assert r.status_code == 200, r.text
    client.user = r.json()["user"]
    return client


@pytest.fixture
def user_client(admin_client):
    """A second, regular user, created with signups switched on."""
    admin_client.put("/admin/settings", json={"allow_signups": True})
    c = make_client()
    r = c.post("/auth/register", json={"username": "bob", "password": "bobpass12"})
    assert r.status_code == 200, r.text
    c.user = r.json()["user"]
    return c


def make_old_database(path):
    """A queue.db from before users existed, with two jobs."""
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL DEFAULT 'queued',
            created_at REAL NOT NULL, sent_at REAL, error TEXT,
            queue_position REAL NOT NULL DEFAULT 0,
            raw_headers TEXT NOT NULL, body_path TEXT NOT NULL, gcode_path TEXT,
            filename TEXT NOT NULL, file_size INTEGER NOT NULL DEFAULT 0,
            tool_count INTEGER NOT NULL DEFAULT 1, use_matl_station INTEGER NOT NULL DEFAULT 0,
            leveling_before_print INTEGER NOT NULL DEFAULT 0, printing_time INTEGER NOT NULL DEFAULT 0,
            total_layers INTEGER NOT NULL DEFAULT 0, material_mappings TEXT,
            content_type TEXT NOT NULL DEFAULT '')"""
    )
    for name in ("old1.gcode.3mf", "old2.gcode.3mf"):
        conn.execute(
            "INSERT INTO jobs (created_at, raw_headers, body_path, filename, queue_position) "
            "VALUES (1, '{}', '', ?, 1)", (name,)
        )
    conn.commit()
    conn.close()
