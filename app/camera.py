"""
MJPEG frame handling for the camera relay.

The relay reads one upstream MJPEG stream (the printer's own camera, or a
go2rtc/Frigate restream) and serves it to many viewers. Upstream streams
differ in their multipart boundary, so the relay splits the stream into JPEG
frames and re-sends them under one fixed boundary of its own. Viewers then get
a Content-Type that is right from the first byte, whatever the source, and a
slow viewer skips frames instead of receiving half of one.
"""
from __future__ import annotations

import re

BOUNDARY = "printerqueueframe"
CONTENT_TYPE = f"multipart/x-mixed-replace; boundary={BOUNDARY}"

# A frame bigger than this means we lost sync with the stream.
_MAX_BUFFER = 8 * 1024 * 1024
_HEADER_END = re.compile(rb"\r?\n\r?\n")
_CONTENT_LENGTH = re.compile(rb"content-length:\s*(\d+)", re.I)


def boundary_from_content_type(content_type: str) -> str | None:
    m = re.search(r'boundary="?([^";]+)"?', content_type or "", re.I)
    if not m:
        return None
    b = m.group(1).strip()
    return b[2:] if b.startswith("--") else b


def part(frame: bytes) -> bytes:
    """One multipart part carrying a JPEG frame, in our own boundary."""
    return (
        f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n"
    ).encode() + frame + b"\r\n"


class MjpegParser:
    """Feed it upstream bytes; it returns the complete JPEG frames found so far."""

    def __init__(self, content_type: str = ""):
        self.boundary = boundary_from_content_type(content_type)
        self.buf = b""
        self._sniffed = False

    def _sniff(self) -> bool:
        # Trust the boundary the stream actually uses over the header: some
        # cameras announce one and send another.
        stripped = self.buf.lstrip(b"\r\n")
        nl = stripped.find(b"\n")
        if nl < 0:
            return False
        line = stripped[:nl].rstrip(b"\r")
        if line.startswith(b"--"):
            self.boundary = line[2:].decode("latin-1")
        self._sniffed = True
        return True

    def feed(self, data: bytes) -> list[bytes]:
        self.buf += data
        if not self._sniffed and not self._sniff():
            return []
        if not self.boundary:
            self.buf = b""
            return []
        delim = b"--" + self.boundary.encode("latin-1")
        frames: list[bytes] = []
        while True:
            start = self.buf.find(delim)
            if start < 0:
                # Keep a tail in case a delimiter is split across reads.
                self.buf = self.buf[-len(delim):]
                break
            m = _HEADER_END.search(self.buf, start + len(delim))
            if not m:
                self.buf = self.buf[start:]
                break
            headers = self.buf[start:m.start()]
            body_at = m.end()
            cl = _CONTENT_LENGTH.search(headers)
            if cl:
                end = body_at + int(cl.group(1))
                if len(self.buf) < end:
                    self.buf = self.buf[start:] if start else self.buf
                    break
                frame = self.buf[body_at:end]
                self.buf = self.buf[end:]
            else:
                nxt = self.buf.find(delim, body_at)
                if nxt < 0:
                    self.buf = self.buf[start:] if start else self.buf
                    break
                frame = self.buf[body_at:nxt].rstrip(b"\r\n")
                self.buf = self.buf[nxt:]
            if frame:
                frames.append(frame)
        if len(self.buf) > _MAX_BUFFER:
            self.buf = b""
        return frames
