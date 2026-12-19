import json
import re
from pathlib import Path

from app.version import __version__

ROOT = Path(__file__).resolve().parent.parent


def test_versions_match():
    """addon/config.yaml and docs/openapi.json must carry the app's version.
    Use scripts/bump_version.py to change all three at once."""
    addon = re.search(r'(?m)^version: "([^"]+)"', (ROOT / "addon" / "config.yaml").read_text()).group(1)
    spec = json.loads((ROOT / "docs" / "openapi.json").read_text())["info"]["version"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)
    assert addon == __version__
    assert spec == __version__
