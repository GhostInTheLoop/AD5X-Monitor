"""The printer's camera stream can be off until asked: the app asks (once automatically, and on Try again)."""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend, RealBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.snapshot import camera_error_text, probe_camera  # noqa: E402

ROOT = Path(__file__).parent.parent
H = {"X-FF-Request": "1"}


def real(reply=True, raises=None):
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))
    sent = []

    class Control:
        async def send_control_command(self, command, args):
            sent.append((command, args))
            if raises:
                raise raises
            return reply

    b._client = SimpleNamespace(control=Control())
    return b, sent


def test_the_start_command_is_the_documented_stream_command():
    b, sent = real()
    assert asyncio.run(b.start_camera()) is True
    assert sent == [("streamCtrl_cmd", {"action": "open"})]


def test_it_is_not_repeated_within_a_few_seconds_but_can_be_asked_again_later():
    b, sent = real()
    assert asyncio.run(b.start_camera()) is True
    assert asyncio.run(b.start_camera()) is False and len(sent) == 1                       # a double click does not send twice
    b._camera_asked -= 10
    assert asyncio.run(b.start_camera()) is True and len(sent) == 2


def test_a_refusal_an_error_or_no_connection_is_reported_not_raised():
    b, _ = real(reply=False)
    assert asyncio.run(b.start_camera()) is False
    b, sent = real(raises=OSError("connection reset"))
    assert asyncio.run(b.start_camera()) is False and len(sent) == 1
    offline = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))
    assert asyncio.run(offline.start_camera()) is False


def client(read_only=False):
    s = Settings(mock=True, poll_seconds=60, read_only=read_only)
    b = MockBackend(s)
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_the_start_route_is_a_guarded_control_action():
    c, b = client()
    with c:
        assert c.post("/api/camera/start").status_code == 403                               # CSRF header required
        assert b.calls == []
        assert c.post("/api/camera/start", headers=H).json() == {"ok": True}
        assert b.calls == [("camera_start",)]
    ro, rb = client(read_only=True)
    with ro:
        assert ro.post("/api/camera/start", headers=H).status_code == 403                    # the read-only view cannot start anything
        assert rb.calls == []


def test_a_server_that_hangs_up_without_video_gets_a_clear_message():
    async def go():
        async def handle(reader, writer):
            await reader.read(1024)
            writer.close()                                                                   # accepts, reads the request, hangs up
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            return await probe_camera(f"http://127.0.0.1:{port}/?action=stream")
    ok, reason = asyncio.run(go())
    assert ok is False and "hung up without sending any video" in reason and "switched off" in reason
    assert "ServerDisconnectedError" not in reason
    import aiohttp
    assert "hung up" in camera_error_text(aiohttp.ServerDisconnectedError(), "")
    assert "did not answer in time" in camera_error_text(asyncio.TimeoutError(), "")
    assert camera_error_text(RuntimeError("x"), "").endswith("(RuntimeError)")


def test_the_page_asks_once_by_itself_and_again_on_try_again_but_never_in_read_only_mode():
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    for needle in ('api("api/camera/start", {})', "!camera.asked && !state.cfg.read_only", "camera.asked = true",
                   'if (!state.cfg.read_only) await startCamera();'):
        assert needle in js, needle
    handler = js[js.index('$("cam").addEventListener("error"'):]
    assert handler.index("camera.asked = true") < handler.index("startSnapshots(why)")           # the first failure asks, only the next one falls back to pictures
