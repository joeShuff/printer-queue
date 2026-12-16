"""
AD5X IFS slot colour palette.

The AD5X touchscreen only draws a slot's colour when the ``rgb`` sent with
``msConfig_cmd`` is an exact, case-sensitive match for one of these 24 firmware
values, written as uppercase ``#RRGGBB`` with the ``#``. Anything else shows as
an empty spool. Palette taken from flashforge-python-api (MIT), which got it from
the firmware.
"""

from __future__ import annotations

import re

AD5X_PALETTE: tuple[tuple[str, str], ...] = (
    ("White", "#FFFFFF"),
    ("Yellow", "#FEF043"),
    ("Light Green", "#DCF478"),
    ("Green", "#0ACC38"),
    ("Dark Green", "#067749"),
    ("Teal", "#0C6283"),
    ("Cyan", "#0DE2A0"),
    ("Light Blue", "#75D9F3"),
    ("Blue", "#45A8F9"),
    ("Dark Blue", "#2750E0"),
    ("Purple", "#46328E"),
    ("Violet", "#A03CF7"),
    ("Magenta", "#F330F9"),
    ("Pink", "#D4B0DC"),
    ("Coral", "#F95D73"),
    ("Red", "#F72224"),
    ("Brown", "#7C4B00"),
    ("Orange", "#F98D33"),
    ("Cream", "#FDEBD5"),
    ("Tan", "#D3C4A3"),
    ("Dark Brown", "#AF7836"),
    ("Gray", "#898989"),
    ("Light Gray", "#BCBCBC"),
    ("Black", "#161616"),
)

_HEX = re.compile(r"[0-9A-F]{6}([0-9A-F]{2})?")


def _rgb(hex_colour: str) -> tuple[int, int, int]:
    return tuple(int(hex_colour[i:i + 2], 16) for i in (0, 2, 4))


def _distance(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    """"Redmean" weighted RGB distance: a cheap approximation of perceived difference."""
    mean_r = (a[0] + b[0]) / 2
    dr, dg, db = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return (2 + mean_r / 256) * dr * dr + 4 * dg * dg + (2 + (255 - mean_r) / 256) * db * db


_PALETTE_RGB = [(hex_colour, _rgb(hex_colour[1:])) for _, hex_colour in AD5X_PALETTE]


def snap_to_ad5x_palette(colour: str) -> str:
    """
    Return the AD5X palette value (``#RRGGBB``) closest to ``colour``.

    Accepts ``RRGGBB``, ``#RRGGBB`` or ``#RRGGBBAA`` (alpha ignored), any case.
    Raises ValueError for anything else.
    """
    clean = colour.strip().lstrip("#").upper()
    if not _HEX.fullmatch(clean):
        raise ValueError(f"not a hex colour: {colour!r}")
    target = _rgb(clean[:6])
    return min(_PALETTE_RGB, key=lambda entry: _distance(entry[1], target))[0]
