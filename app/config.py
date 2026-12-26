"""
Configuration loaded from environment variables.
"""
import os


class Settings:
    # --- Storage ---
    DATA_DIR: str = os.getenv("DATA_DIR", os.path.join(os.getcwd(), "data"))
    UPLOAD_DIR: str = os.path.join(DATA_DIR, "uploads")
    DB_PATH: str = os.path.join(DATA_DIR, "queue.db")

    # --- Printer connection (FlashForge AD5X LAN mode) ---
    PRINTER_IP: str = os.getenv("PRINTER_IP", "")
    PRINTER_SERIAL: str = os.getenv("PRINTER_SERIAL", "")
    PRINTER_CHECK_CODE: str = os.getenv("PRINTER_CHECK_CODE", "")

    # --- Camera ---
    # If set, the UI and /printer/stream will use this URL instead of
    # fetching the stream URL from the printer's /detail endpoint.
    # Useful for pointing at a Frigate/go2rtc restream that handles
    # the single-connection limitation externally.
    # Must be an HTTP MJPEG stream, not RTSP. Example (go2rtc, also inside
    # Frigate): http://<host>:1984/api/stream.mjpeg?src=<camera>
    CAMERA_STREAM_URL: str | None = os.getenv("CAMERA_STREAM_URL") or None

    # --- Home Assistant (notifications) ---
    # Only needed outside the add-on, which gets its own access.
    HA_URL: str = os.getenv("HA_URL", "")
    HA_TOKEN: str = os.getenv("HA_TOKEN", "")


settings = Settings()