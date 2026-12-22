"""Which IFS slot shows as current. The AD5X can report slot 1 while printing from another."""
import pytest

from app import access, db, printer_link, users_db


def _job(slots, use_matl_station=True):
    job = db.add_job(
        raw_headers={}, body_path="", content_type="", filename="part.gcode.3mf",
        file_size=10, tool_count=1, use_matl_station=use_matl_station, leveling_before_print=False,
        printing_time=60, total_layers=10, owner_id=None,
        material_mappings=[{"toolId": i, "slotId": s} for i, s in enumerate(slots)],
    )
    users_db.set_setting("current_job_id", str(job["id"]))
    return job["id"]


def _detail(reported, status="printing", file="part.gcode.3mf"):
    return {"status": status, "printFileName": file, "matlStationInfo": {"currentSlot": reported}}


@pytest.mark.parametrize("slots, reported, expected", [
    ([2], 1, 2),        # the bug: printing from 2, printer says 1
    ([2], 0, 2),
    ([2], 2, 2),
    ([2, 2], 1, 2),     # two tools fed from one slot
    ([1, 3, 2], 1, None),  # multi-colour: the printer's value doesn't follow it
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
    from app.config import settings

    async def fake_proxy(path, body):
        return {"detail": _detail(1)}

    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")
    _job([2])
    assert admin_client.get("/queue/status").json()["printer"]["current_slot"] == 2


def test_station_changes_are_logged_once_during_a_print(caplog, monkeypatch):
    monkeypatch.setattr(printer_link, "_last_station", None)
    caplog.set_level("INFO", logger="printer_link")
    for reported, status in [(1, "ready"), (1, "printing"), (1, "printing"), (3, "printing"), (3, "completed")]:
        printer_link._log_station({"detail": _detail(reported, status)})
    assert [r.getMessage().count("'currentSlot': 1") for r in caplog.records] == [1, 0]


@pytest.mark.parametrize("result", [None, [], {}, {"detail": None}, {"detail": {"status": "printing"}}])
def test_logging_copes_with_odd_answers(result):
    printer_link._log_station(result)
