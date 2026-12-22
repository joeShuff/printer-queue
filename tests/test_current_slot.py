"""Which IFS slot shows as current. The AD5X can report slot 1 while printing from another."""
import zipfile

import pytest

from app import access, db, users_db
from app.threemf import tool_changes


def _job(slots, use_matl_station=True):
    job = db.add_job(
        raw_headers={}, body_path="", content_type="", filename="part.gcode.3mf",
        file_size=10, tool_count=1, use_matl_station=use_matl_station, leveling_before_print=False,
        printing_time=60, total_layers=10, owner_id=None,
        material_mappings=[{"toolId": i, "slotId": s} for i, s in enumerate(slots)],
    )
    users_db.set_setting("current_job_id", str(job["id"]))
    return job["id"]


def _detail(reported, status="printing", file="part.gcode.3mf", progress=0.5):
    return {"status": status, "printFileName": file, "printProgress": progress, "matlStationInfo": {"currentSlot": reported}}


@pytest.mark.parametrize("slots, reported, expected", [
    ([2], 1, 2),        # the bug: printing from 2, printer says 1
    ([2], 0, 2),
    ([2], 2, 2),
    ([2, 2], 1, 2),     # two tools fed from one slot
    ([1, 3, 2], 1, None),  # multi-colour, and no sliced file to follow
    ([2, 3], 3, None),
    ([], 1, 1),
    (["x", None, 9], 1, 1),
])
def test_job_mapping_wins_while_printing(client, slots, reported, expected):
    _job(slots)
    assert access.current_slot(_detail(reported)) == expected


@pytest.mark.parametrize("status", ["heating", "calibrate_doing", "pausing", "pause"])
def test_whole_print_counts(client, status):
    _job([2])
    assert access.current_slot(_detail(1, status)) == 2


@pytest.mark.parametrize("status", ["ready", "completed", "cancel", "busy"])
def test_printer_is_trusted_outside_a_print(client, status):
    _job([2])
    assert access.current_slot(_detail(3, status)) == 3


def test_printer_is_trusted_for_prints_we_cannot_map(client):
    assert access.current_slot(_detail(1)) == 1
    _job([2])
    assert access.current_slot(_detail(1, file="started-on-screen.3mf")) == 1
    _job([2], use_matl_station=False)
    assert access.current_slot(_detail(1)) == 1


def test_no_material_station(client):
    assert access.current_slot({"status": "ready"}) is None


def test_status_uses_it(admin_client, monkeypatch):
    from app import printer_link
    from app.config import settings

    async def fake_proxy(path, body):
        return {"detail": _detail(1)}

    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")
    _job([2])
    assert admin_client.get("/queue/status").json()["printer"]["current_slot"] == 2


def _sliced(tmp_path, changes, size=100_000):
    """A sliced file with tool changes at these percents: [(percent, tool), ...]."""
    gcode = b""
    for percent, tool in changes:
        gcode = gcode.ljust(int(size * percent / 100) - 1, b";") + b"\nT%d\n" % tool
    path = tmp_path / "part.gcode.3mf"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_6.gcode", gcode.ljust(size, b";"))
    return str(path)


# Tool changes as in a real print, whose progress paused at 4% and at 9%.
REAL = [(0.24, 4), (4.49, 2), (9.86, 1)]


@pytest.mark.parametrize("progress, expected", [
    (0, 1), (0.03, 1),
    (0.04, 3),  # changing, or just changed
    (0.05, 3), (0.08, 3),
    (0.09, 2), (0.29, 2), (0.5, 2), (1, 2),
])
def test_multi_colour_follows_the_tool_changes(client, tmp_path, progress, expected):
    job_id = _job([])
    db.set_gcode_path(job_id, _sliced(tmp_path, REAL))
    db.update_material_mappings(job_id, [
        {"toolId": 4, "slotId": 1}, {"toolId": 2, "slotId": 3}, {"toolId": 1, "slotId": 2},
    ])
    assert access.current_slot(_detail(1, progress=progress)) == expected


def test_no_guess_when_colours_change_within_one_percent(client, tmp_path):
    db.set_gcode_path(_job([1, 3]), _sliced(tmp_path, [(0.2, 0), (50.2, 1), (50.6, 0), (70.1, 1)]))
    assert access.current_slot(_detail(1, progress=0.49)) == 1
    assert access.current_slot(_detail(1, progress=0.50)) is None
    assert access.current_slot(_detail(1, progress=0.51)) == 1
    assert access.current_slot(_detail(1, progress=0.70)) == 3


def test_no_guess_for_a_tool_that_is_not_mapped(client, tmp_path):
    db.set_gcode_path(_job([1, 3]), _sliced(tmp_path, [(0.2, 7)]))
    assert access.current_slot(_detail(1)) is None


def test_unreadable_files_have_no_tool_changes(tmp_path):
    broken = tmp_path / "broken.gcode.3mf"
    broken.write_bytes(b"not a zip")
    assert tool_changes(broken) == ()
    assert tool_changes(tmp_path / "missing.gcode.3mf") == ()
