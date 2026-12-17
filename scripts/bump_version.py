#!/usr/bin/env python3
"""Bump the release version everywhere it lives.

    python scripts/bump_version.py patch|minor|major
    python scripts/bump_version.py 2.3.0

Updates app/version.py, addon/config.yaml (which tags the Home Assistant
add-on images) and docs/openapi.json, then prints the new version.
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILES = {
    ROOT / "app" / "version.py": r'(__version__ = ")([^"]+)(")',
    ROOT / "addon" / "config.yaml": r'(?m)(^version: ")([^"]+)(")',
    ROOT / "docs" / "openapi.json": r'("version": ")([^"]+)(")',
}


def current() -> str:
    path, pattern = next(iter(FILES.items()))
    return re.search(pattern, path.read_text()).group(2)


def next_version(old: str, part: str) -> str:
    if re.fullmatch(r"\d+\.\d+\.\d+", part):
        return part
    major, minor, patch = map(int, old.split("."))
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    if part == "patch":
        return f"{major}.{minor}.{patch + 1}"
    sys.exit(f"Expected patch, minor, major or X.Y.Z, got {part!r}")


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    new = next_version(current(), sys.argv[1])
    for path, pattern in FILES.items():
        text = path.read_text()
        updated, count = re.subn(pattern, rf"\g<1>{new}\g<3>", text, count=1)
        if count != 1:
            sys.exit(f"No version found in {path.relative_to(ROOT)}")
        path.write_text(updated)
    print(new)


if __name__ == "__main__":
    main()
