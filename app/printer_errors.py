"""
What the AD5X's error codes mean.

The codes and their wiki links are the ones FlashForge's own slicer knows
(PrinterErrorMsgDlg.cpp in github.com/FlashForge/orca-flashforge).
"""

_WIKI = "https://wiki.flashforge.com/en/ad5x/error_code_list_ad5x#"

# code -> (message, heading on FlashForge's wiki page)
_ERRORS: dict[str, tuple[str, str]] = {
    "E0001": ("A move went out of range. Home the printer again.",
              "e0001-printer-out-of-range-please-home-again"),
    "E0002": ("Lost contact with the main control board (MCU).",
              "e0002-communication-with-mcu-interrupted"),
    "E0003": ("A motor driver (TMC) reported a fault.",
              "e0003-xyze-tmc-error-gstat"),
    "E0004": ("Can't communicate with a motor driver (TMC).",
              "e0004-xyze-motor-tmc-chip-communication-error"),
    "E0005": ("Can't connect to the main control board (MCU).",
              "e0005-mcu-unable-to-connect"),
    "E0006": ("The nozzle is below its minimum temperature.",
              "e0006-nozzle-temperature-below-minimum-temperature"),
    "E0007": ("The nozzle isn't heating as expected.",
              "e0007-extruder-t0-not-heating-as-expected"),
    "E0008": ("The second nozzle isn't heating as expected.",
              "e0008-extruder-t1-not-heating-as-expected"),
    "E0009": ("The bed isn't heating as expected.",
              "e0009-heated-bed-not-heating-as-expected"),
    "E0010": ("The chamber isn't heating as expected.",
              "e0010-chamber-not-heating-as-expected"),
    "E0011": ("The printer's host software failed. Restart the printer.",
              "e0011-host-error-please-restart"),
    "E0012": ("X-axis homing failed: its sensor wasn't triggered.",
              "e0012-x-axis-homing-error-x-axis-sensor-not-triggered"),
    "E0013": ("Y-axis homing failed: its sensor wasn't triggered.",
              "e0013-y-axis-homing-error-y-axis-sensor-not-triggered"),
    "E0014": ("Z-axis homing failed: its sensor wasn't triggered.",
              "e0014-z-axis-homing-error-z-axis-sensor-not-triggered"),
    "E0015": ("The nozzle temperature reads below -10°C.",
              "e0015-extruder-temperature-10"),
    "E0016": ("The bed temperature reads below -10°C.",
              "e0016-heated-bed-temperature-10"),
    "E0017": ("Too many commands are queued on the printer.",
              "e0017-command-exceeds-queue-limit"),
    "E0018": ("The printer couldn't load its language. Try again.",
              "e0018-language-initialization-failed-please-retry"),
    "E0019": ("Can't read the USB drive.",
              "e0019-usb-flash-drive-read-error"),
    "E0020": ("The live video service failed.",
              "e0020-real-time-video-service-failure"),
    "E0021": ("The camera couldn't be switched on.",
              "e0021-failed-to-enable-the-camera-please-check"),
    "E0022": ("The printer is out of storage space.",
              "e0022-insufficient-storage-space"),
    "E0028": ("Copying a file failed.",
              "e0028-file-copy-error"),
    "E0029": ("Downloading the model failed.",
              "e0029-model-download-failed"),
    "E0041": ("The leveling sensor can't be reset.",
              "e0041-leveling-sensor-data-cannot-be-cleared-please-check"),
    "E0042": ("The leveling sensor wasn't triggered.",
              "e0042-leveling-sensor-not-triggered-please-check"),
    "E0043": ("The leveling sensor triggered too early.",
              "e0043-leveling-sensor-triggered-early-please-check"),
    "E0046": ("Bed temperature control failed.",
              "e0046-heated-bed-temperature-control-error"),
    "E0047": ("The bed took too long to heat.",
              "e0047-heated-bed-heating-timeout"),
    "E0048": ("Nozzle temperature control failed.",
              "e0048-extruder-temperature-control-error"),
    "E0075": ("The nozzle is too low.",
              "e0075-nozzle-too-low"),
    "E0076": ("The nozzle is too high.",
              "e0076-nozzle-too-high"),
    "E0077": ("The chamber took too long to heat.",
              "e0077-chamber-heating-timeout"),
    "E0078": ("Chamber heating failed: the left heater fan is too slow.",
              "e0078-chamber-heating-failed-left-heating-fan-speed-too-low"),
    "E0079": ("Chamber heating failed: the right heater fan is too slow.",
              "e0079-chamber-heating-failed-right-heating-fan-speed-too-low"),
    "E0080": ("The chamber temperature is abnormal. Its air outlet sensor may be damaged.",
              "e0080-abnormal-chamber-temperature-air-outlet-temperature-sensor-may-be-damaged"),
    "E0083": ("The air filter fan is too slow or has stopped.",
              "e0083-air-filter-fan-speed-too-low-or-stopped"),
    "E0100": ("IFS slot 1 took too long to feed filament.",
              "e0100-channel-1-feeding-timeout"),
    "E0101": ("IFS slot 2 took too long to feed filament.",
              "e0101-channel-2-feeding-timeout"),
    "E0102": ("IFS slot 3 took too long to feed filament.",
              "e0102-channel-3-feeding-timeout"),
    "E0103": ("IFS slot 4 took too long to feed filament.",
              "e0103-channel-4-feeding-timeout"),
    "E0104": ("IFS slot 1 took too long to retract filament.",
              "e0104-channel-1-retracting-timeout"),
    "E0105": ("IFS slot 2 took too long to retract filament.",
              "e0105-channel-2-retracting-timeout"),
    "E0106": ("IFS slot 3 took too long to retract filament.",
              "e0106-channel-3-retracting-timeout"),
    "E0107": ("IFS slot 4 took too long to retract filament.",
              "e0107-channel-4-retracting-timeout"),
    "E0108": ("Filament didn't reach the extruder.",
              "e0108-failed-to-feed-filament-to-the-extruder"),
    "E0109": ("An IFS odometer roller isn't turning.",
              "e0109-ifs-odometer-roller-1234-not-moving"),
    "E0110": ("The filament type doesn't match.",
              "e0110-filament-type-mismatch"),
    "E0111": ("The leveling data is abnormal.",
              "e0111-abnormal-leveling-data"),
    "E0112": ("The print is taller than the Z axis allows.",
              "e0112-leveling-triggered-early"),
    "E0113": ("The extruder's filament sensor reported an error.",
              "e0113-filament-is-detected-in-the-extruder-please-check-the-feeding-position-and-clean-it-manually-or-check-the-condition-of-the-nozzle-sensor"),
    "E0114": ("The IFS failed to home.",
              "e0114-ifs-homing-error"),
    "E0115": ("The lidar couldn't focus.",
              "e0115-the-laser-radar-has-failed-to-focus-please-check-the-laser-radar"),
    "E0116": ("Internal priming error. Copy the printer's logs.",
              "e0116-exception-in-priming_handler-please-copy-the-logs"),
    "E0117": ("Internal flushing error. Copy the printer's logs.",
              "e0117-exception-in-flush_handler-please-copy-the-logs"),
    "E0118": ("Internal command error. Copy the printer's logs.",
              "e0118-internal-error-on-command-please-copy-the-logs"),
    "E0119": ("Internal timing error. Copy the printer's logs.",
              "e0119-timing-error-please-copy-the-logs"),
    "E0120": ("The printer's system restarted. Copy its logs.",
              "e0120-system-restarted-please-copy-the-logs"),
    "E0121": ("No reply on the printer's internal SPI bus.",
              "e0121-the-spi_transfer_response-cannot-be-obtained"),
    "E0122": ("Nozzle temperature error.",
              "e0122-extruder-temperature-error"),
    "E0123": ("Bed temperature error.",
              "e0123-platform-temperature-error"),
}


def describe(code: str) -> dict[str, str] | None:
    """The message and help link for an error code, or None if we don't know it."""
    if code not in _ERRORS:
        return None
    message, anchor = _ERRORS[code]
    return {"message": message, "url": _WIKI + anchor}


def filament_out(detail: dict) -> dict | None:
    """
    The IFS slot in use, and whether it has filament again, if the print is
    paused with no filament at the extruder. Else None.

    The printer sends no error code when a slot runs out, though its own
    screen says so. What changes is hasRightFilament, the extruder's sensor:
    checked on a real AD5X, it's false after a runout and stays true when
    someone pauses by hand.
    """
    if str(detail.get("status") or "").lower() not in ("pause", "paused"):
        return None
    # An error code, such as a feeding timeout, has its own explanation.
    if detail.get("hasRightFilament") is not False or detail.get("errorCode"):
        return None
    matl = detail.get("matlStationInfo") or {}
    # Not currentSlot, which doesn't follow colour changes. 0 means none.
    loaded = matl.get("currentLoadSlot")
    for slot in matl.get("slotInfos") or []:
        if loaded and slot.get("slotId") == loaded:
            return {"slot": loaded, "refilled": bool(slot.get("hasFilament"))}
    return None
