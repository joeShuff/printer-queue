"""What a job was sliced for, next to what its slots hold now."""
import zipfile

from app import db, printer_link
from app.config import settings
from app.threemf import extract_tool_materials

from .conftest import add_job

SLICE_INFO = """<config><plate>
  <filament id="1" tray_info_idx="" type="PLA" color="#FFFFFF" used_g="1"/>
  <filament id="3" type="PETG" color="#000000"/>
</plate></config>"""


def _sliced(path, xml=SLICE_INFO):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", xml)
    return path


def test_tool_materials_from_3mf(tmp_path):
    assert extract_tool_materials(_sliced(tmp_path / "a.gcode.3mf")) == {0: "PLA", 2: "PETG"}


def test_tool_materials_unknown(tmp_path):
    broken = tmp_path / "broken.gcode.3mf"
    broken.write_bytes(b"not a zip")
    assert extract_tool_materials(broken) == {}
    assert extract_tool_materials(tmp_path / "missing.gcode.3mf") == {}
    assert extract_tool_materials(tmp_path / "plain.gcode") == {}
    assert extract_tool_materials(None) == {}


def test_queue_reports_file_and_live_slot_material(admin_client, tmp_path, monkeypatch):
    """The slot's name comes from the printer, so a spool swapped after upload shows up."""
    async def fake_proxy(path, body):
        return {"code": 0, "detail": {"matlStationInfo": {"slotInfos": [
            {"slotId": 2, "hasFilament": True, "materialName": "PETG", "materialColor": "#000000"}]}}}
    monkeypatch.setattr(printer_link, "proxy", fake_proxy)
    monkeypatch.setattr(settings, "PRINTER_IP", "10.0.0.2")

    job = add_job(admin_client.user["id"])
    db.set_gcode_path(job["id"], str(_sliced(tmp_path / "part.gcode.3mf")))
    db.update_material_mappings(job["id"], [{"toolId": 0, "slotId": 2, "materialName": "PLA"}])

    listed = admin_client.get("/queue").json()["jobs"][0]
    assert listed["tool_materials"]["0"] == "PLA"
    assert listed["material_mappings"][0]["materialName"] == "PETG"
