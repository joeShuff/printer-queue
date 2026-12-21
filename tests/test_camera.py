"""The camera relay re-frames any MJPEG source under its own boundary."""
import asyncio

from app import camera
from app.main import _offer_frame


def _stream(boundary, frames, content_length=True, crlf=b"\r\n"):
    out = b""
    for f in frames:
        out += b"--" + boundary + crlf + b"Content-Type: image/jpeg" + crlf
        if content_length:
            out += b"Content-Length: " + str(len(f)).encode() + crlf
        out += crlf + f + crlf
    return out


FRAMES = [b"\xff\xd8one\xff\xd9", b"\xff\xd8two--frame-ish\xff\xd9", b"\xff\xd8three\xff\xd9"]


def _feed_bytewise(parser, data, step):
    got = []
    for i in range(0, len(data), step):
        got += parser.feed(data[i:i + step])
    return got


def test_go2rtc_stream_with_content_length():
    data = _stream(b"frame", FRAMES)
    for step in (1, 7, 4096):
        p = camera.MjpegParser("multipart/x-mixed-replace; boundary=frame")
        assert _feed_bytewise(p, data, step) == FRAMES


def test_printer_stream_without_content_length():
    # Without Content-Length a frame ends at the next boundary.
    data = _stream(b"boundarydonotcross", FRAMES, content_length=False)
    p = camera.MjpegParser("multipart/x-mixed-replace;boundary=boundarydonotcross")
    assert _feed_bytewise(p, data, 5) == FRAMES[:-1]


def test_boundary_comes_from_the_stream_when_the_header_differs():
    data = _stream(b"actual", FRAMES)
    p = camera.MjpegParser("multipart/x-mixed-replace; boundary=announced")
    assert p.feed(data) == FRAMES


def test_boundary_parsing():
    assert camera.boundary_from_content_type('multipart/x-mixed-replace; boundary="--abc"') == "abc"
    assert camera.boundary_from_content_type("multipart/x-mixed-replace;boundary=frame") == "frame"
    assert camera.boundary_from_content_type("image/jpeg") is None


def test_output_parts_parse_back():
    data = b"".join(camera.part(f) for f in FRAMES)
    assert camera.MjpegParser(camera.CONTENT_TYPE).feed(data) == FRAMES


def test_slow_viewer_skips_to_newest_frames():
    q = asyncio.Queue(maxsize=2)
    for f in FRAMES:
        _offer_frame(q, f)
    assert [q.get_nowait(), q.get_nowait()] == FRAMES[1:]
