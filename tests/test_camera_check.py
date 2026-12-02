"""The camera card says why the live view cannot open, instead of showing a broken picture."""
import asyncio
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

import ffdash.snapshot as snap  # noqa: E402
from ffdash.backend import MockBackend, RealBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.snapshot import camera_problem, probe_camera  # noqa: E402

ROOT = Path(__file__).parent.parent
FRAME = b"\xff\xd8\xff\xe0" + b"\x01" * 400 + b"\xff\xd9"


class Cam:
    """A fake camera. mode: ok, notfound, html, silent."""

    def __init__(self, mode="ok"):
        self.mode = mode

    async def __aenter__(self):
        async def handle(request):
            if self.mode == "notfound":
                return web.Response(status=404)
            if self.mode == "html":
                return web.Response(text="<html>camera settings</html>", content_type="text/html")
            if self.mode == "silent":
                await asyncio.sleep(3)
                return web.Response(status=200)
            resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=frame"})
            await resp.prepare(request)
            try:
                for _ in range(3):
                    await resp.write(b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + FRAME + b"\r\n")
                    await asyncio.sleep(0.02)
            except (ConnectionResetError, asyncio.CancelledError):
                pass
            return resp

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handle)
        self.runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/?action=stream"
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()


def probe(mode):
    async def go():
        async with Cam(mode) as cam:
            return await probe_camera(cam.url)
    return asyncio.run(go())


# ---------------------------------------------------------------- the reasons


def test_what_makes_an_answer_unusable():
    assert camera_problem(200, "multipart/x-mixed-replace; boundary=frame") == ""
    assert camera_problem(200, "Multipart/X-Mixed-Replace;boundary=x") == ""
    assert camera_problem(404, "text/html") == "The camera answered with HTTP 404"
    assert camera_problem(503, "multipart/x-mixed-replace") == "The camera answered with HTTP 503"
    assert "not with a video stream" in camera_problem(200, "text/html") and "'text/html'" in camera_problem(200, "text/html")
    assert "image/jpeg" in camera_problem(200, "image/jpeg")                                                      # a single picture is not a stream
    assert "'nothing'" in camera_problem(200, "")
    weird = camera_problem(200, "text/x\x00\x1b[31m" + "y" * 200)
    assert "\x00" not in weird and "\x1b" not in weird and len(weird) < 160                                       # nothing hostile is echoed back


def test_the_check_names_each_problem_in_plain_words(monkeypatch):
    assert probe("ok") == (True, "")
    assert probe("notfound") == (False, "The camera answered with HTTP 404")
    ok, reason = probe("html")
    assert ok is False and "not with a video stream" in reason
    monkeypatch.setattr(snap, "PROBE_READ_S", 0.4)
    assert probe("silent") == (False, "The camera did not answer in time")
    assert asyncio.run(probe_camera("")) == (False, "The printer did not report a camera address")
    ok, reason = asyncio.run(probe_camera("http://127.0.0.1:9/?action=stream"))
    assert ok is False and reason.startswith("Could not connect to the camera")
    ok, reason = asyncio.run(probe_camera("not a url"))
    assert ok is False and "failed" in reason


# ---------------------------------------------------------------- the printer reports a camera but no address


def test_the_usual_address_is_used_when_the_printer_has_a_camera_but_gives_none():
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))
    b.host = "192.168.1.50"
    usual = "http://192.168.1.50:8080/?action=stream"
    assert b._camera_url(SimpleNamespace(camera_stream_url="", has_camera=True)) == usual
    assert b._camera_url(SimpleNamespace(camera_stream_url="", has_camera=False)) == ""                         # no camera: no address
    assert b._camera_url(SimpleNamespace(camera_stream_url="http://192.168.1.50:8080/?action=stream", has_camera=False)) == usual
    assert b._camera_url(SimpleNamespace(camera_stream_url="http://192.168.1.50:9000/x", has_camera=True)) == "http://192.168.1.50:9000/x"
    for foreign in ("http://evil.example/x", "https://192.168.1.50/x", "ftp://192.168.1.50/x", "http://169.254.169.254/latest"):
        assert b._camera_url(SimpleNamespace(camera_stream_url=foreign, has_camera=True)) == usual               # never a host other than the printer
    assert b._camera_url(SimpleNamespace()) == ""


# ---------------------------------------------------------------- the web API


def check(camera_url):
    s = Settings(mock=True, poll_seconds=60)
    b = MockBackend(s)
    b.camera_url = camera_url
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_the_check_endpoint_reports_the_reason_and_logs_each_new_problem_once(caplog):
    # servers must stay up while the app is queried, so drive everything inside one event loop with a thread-less client
    import httpx

    async def go():
        async with Cam("ok") as good, Cam("notfound") as missing, Cam("html") as page:
            s = Settings(mock=True, poll_seconds=60)
            b = MockBackend(s)
            app = create_app(s, b)
            out = []
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:
                for url in (missing.url, missing.url, missing.url, page.url, good.url, missing.url):
                    b.camera_url = url
                    out.append((await c.get("/api/camera/check")).json())
            return out
    with caplog.at_level(logging.INFO, logger="ffdash"):
        out = asyncio.run(go())
    assert [o["ok"] for o in out] == [False, False, False, False, True, False]
    assert out[0]["reason"] == "The camera answered with HTTP 404" and "video stream" in out[3]["reason"] and out[4]["reason"] == ""
    camera_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Camera:")]
    assert len(camera_lines) == 3                                                                                  # 404 (once), page, then 404 again after a good answer
    assert camera_lines[0] == "Camera: The camera answered with HTTP 404"


def test_the_check_endpoint_without_a_camera_and_the_mock_camera_capability():
    c, b = check("")
    with c:
        r = c.get("/api/camera/check").json()
        assert r == {"ok": False, "reason": "The printer did not report a camera address", "last_viewer": None}
        assert c.get("/api/camera").status_code == 404
        assert c.get("/api/status").json()["caps"]["camera"] is False
    c2, _ = check("http://127.0.0.1:9/x")
    with c2:
        assert c2.get("/api/status").json()["caps"]["camera"] is True                                               # it says it has a camera...
        assert c2.get("/api/camera/check").json()["ok"] is False                                                    # ...and the check explains it cannot be opened


def test_the_page_stops_retrying_and_shows_the_reason_with_a_try_again_button():
    html = (ROOT / "ad5x_monitor/ffdash/static/index.html").read_text(encoding="utf-8")
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    for needle in ('id="cam-msg"', 'id="cam-msg-text"', 'id="cam-retry"'):
        assert needle in html, needle
    for needle in ("const camera = { failed: false, asked: false, snapshots: false", "!camera.failed", 'api("api/camera/check")', "camera.failed = true", "camera.failed = false", "r.reason"):
        assert needle in js, needle


# ---------------------------------------------------------------- a camera that is not the printer's own


def test_the_message_names_where_it_tried_but_nothing_more():
    ok, reason = asyncio.run(probe_camera("http://127.0.0.1:9/private/path?token=SECRET&x=1"))
    assert ok is False and "127.0.0.1:9" in reason and "SECRET" not in reason and "private" not in reason
    from ffdash.snapshot import _where
    assert _where("http://cam.local:8080/?action=stream") == "cam.local:8080"
    assert _where("http://a\x00b\x1b[31m.example/x") .count("\x1b") == 0 and len(_where("http://" + "h" * 200 + "/x")) <= 60
    assert _where("") == "that address" and _where("http://[bad/x") == "that address"


def test_the_camera_address_option_is_validated():
    ok = "http://192.168.1.50:8080/?action=stream"
    Settings(mock=True, camera_url=ok).validate()
    Settings(mock=True, camera_url="https://cam.example/stream.mjpg").validate()
    Settings(mock=True, camera_url="").validate()
    for bad in ("rtsp://192.168.1.50/stream", "ftp://x/y", "192.168.1.50:8080", "http://", "http://user:pw@cam/x", "http://cam/a b", "http://cam/\x00",
                "http://cam/\n", "javascript:alert(1)", "http://" + "a" * 300 + "/x", "file:///etc/passwd"):
        with pytest.raises(Exception) as e:
            Settings(mock=True, camera_url=bad).validate()
        assert "camera address" in str(e.value), bad
    assert Settings.from_env({"FF_MOCK": "1", "FF_CAMERA_URL": f"  {ok}  "}).camera_url == ok


def test_the_option_overrides_the_printers_own_address_and_makes_the_card_appear():
    own = "http://192.168.1.50:8080/?action=stream"
    elsewhere = "http://192.168.1.77:8081/video.mjpg"
    plain = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))
    plain.host = "192.168.1.50"
    assert plain._camera_url(SimpleNamespace(camera_stream_url="", has_camera=True)) == own
    assert plain._camera_url(SimpleNamespace(camera_stream_url="http://evil.example/x", has_camera=True)) == own      # a printer cannot redirect it
    set_up = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50", camera_url=elsewhere))
    set_up.host = "192.168.1.50"
    assert set_up._camera_url(SimpleNamespace(camera_stream_url="", has_camera=False)) == elsewhere                   # works with no camera reported
    assert set_up._camera_url(SimpleNamespace(camera_stream_url="http://evil.example/x", has_camera=True)) == elsewhere
    st = {"caps": {"camera": False}}
    assert set_up._with_camera_option(st)["caps"]["camera"] is True
    assert plain._with_camera_option({"caps": {"camera": False}})["caps"]["camera"] is False                        # no option: no change
    assert set_up._with_camera_option({}) == {} and set_up._with_camera_option({"caps": None}) == {"caps": None}


def test_the_option_is_in_the_manifest_the_environment_and_the_docs():
    import importlib

    import yaml
    cfg = yaml.safe_load((ROOT / "ad5x_monitor/config.yaml").read_text(encoding="utf-8"))
    assert cfg["options"]["camera_url"] == "" and cfg["schema"]["camera_url"] == "str?" and set(cfg["options"]) == set(cfg["schema"])
    tr = yaml.safe_load((ROOT / "ad5x_monitor/translations/en.yaml").read_text(encoding="utf-8"))
    assert set(tr["configuration"]) == set(cfg["options"])
    run = importlib.import_module("run")
    assert run.env_from_options({"check_code": "12345678"})["FF_CAMERA_URL"] == ""
    assert run.env_from_options({"check_code": "12345678", "camera_url": " http://c/x "})["FF_CAMERA_URL"] == "http://c/x"
    docs = (ROOT / "ad5x_monitor/DOCS.md").read_text(encoding="utf-8")
    assert "Camera stream address" in docs and "MJPEG" in docs
