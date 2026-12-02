"""The camera test: which ways of reaching the camera work, in plain words."""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

import ffdash.server as server_mod  # noqa: E402
from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.snapshot import diagnose_camera  # noqa: E402

ROOT = Path(__file__).parent.parent
FRAME = b"\xff\xd8\xff\xe0" + b"\x01" * 3000 + b"\xff\xd9"


class FakeCamera:
    """A tiny HTTP server on a real port. behaviour: hangup (stream and picture), snapshot_only, all_ok, page_only."""

    def __init__(self, behaviour):
        self.behaviour, self.requests = behaviour, []

    async def __aenter__(self):
        async def handle(reader, writer):
            try:
                request = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError):
                writer.close()
                return
            first = request.split(b"\r\n", 1)[0].decode()
            self.requests.append(first)
            stream, snap = "action=stream" in first, "action=snapshot" in first
            if self.behaviour == "hangup" or (self.behaviour == "snapshot_only" and stream) or (self.behaviour == "page_only" and (stream or snap)):
                writer.close()
                return
            if stream and self.behaviour == "headers_only":                                      # says "video" but never sends a picture
                writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: multipart/x-mixed-replace;boundary=f\r\n\r\n")
            elif stream:
                writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: multipart/x-mixed-replace;boundary=f\r\n\r\n--f\r\nContent-Type: image/jpeg\r\n\r\n" + FRAME + b"\r\n")
            elif snap:
                writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(FRAME) + FRAME)
            else:
                body = b"<html>camera</html>"
                writer.write(b"HTTP/1.0 200 OK\r\nContent-Type: text/html\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            await writer.drain()
            writer.close()

        self.server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


def run(behaviour, **kw):
    async def go():
        async with FakeCamera(behaviour) as cam:
            return await diagnose_camera("127.0.0.1", cam.port, other_ports=(), timeout=1.5, **kw), cam
    return asyncio.run(go())


def by_test(results):
    return {r["test"]: r for r in results}


def test_a_camera_that_hangs_up_on_the_stream_but_gives_single_pictures():
    results, cam = run("snapshot_only")
    t = by_test(results)
    assert t[f"Port {cam.port}"]["ok"] is True
    assert t["Live stream (HTTP/1.1)"]["ok"] is False and t["Live stream (HTTP/1.1)"]["result"] == "The camera hung up without answering"
    assert "video" not in t["Live stream (HTTP/1.1)"]["result"]                                  # not a claim about video for a test that may not be about video
    assert t["Live stream (HTTP/1.0)"]["ok"] is False
    assert t["Single picture"]["ok"] is True and "picture of" in t["Single picture"]["result"] and "image/jpeg" in t["Single picture"]["result"]
    assert t["Camera start page"]["ok"] is True and "text/html" in t["Camera start page"]["result"]


def test_a_healthy_camera_passes_every_test():
    results, _ = run("all_ok")
    t = by_test(results)
    assert all(r["ok"] for r in results)
    assert "picture of" in t["Live stream (HTTP/1.1)"]["result"] and "multipart/x-mixed-replace" in t["Live stream (HTTP/1.1)"]["result"]
    assert "picture of" in t["Live stream (HTTP/1.0)"]["result"]                                 # the older protocol version works too


def test_a_camera_with_only_a_web_page_and_a_camera_that_ignores_everything():
    t = by_test(run("page_only")[0])
    assert t["Camera start page"]["ok"] is True and t["Single picture"]["ok"] is False and t["Live stream (HTTP/1.1)"]["ok"] is False
    t = by_test(run("hangup")[0])
    assert not any(r["ok"] for name, r in t.items() if name != next(n for n in t if n.startswith("Port")))
    assert "hung up" in t["Camera start page"]["result"]


def test_a_stream_that_promises_video_but_sends_no_picture_is_not_a_pass():
    t = by_test(run("headers_only")[0])
    assert t["Live stream (HTTP/1.1)"]["ok"] is False and "no picture arrived" in t["Live stream (HTTP/1.1)"]["result"]


def test_a_closed_port_and_an_unknown_host_are_reported_without_http_tests():
    results = asyncio.run(diagnose_camera("127.0.0.1", 9, other_ports=(), timeout=1.0))
    assert results == [{"test": "Port 9", "ok": False, "result": "does not answer"}]
    assert asyncio.run(diagnose_camera("")) == [{"test": "Camera address", "ok": False, "result": "The printer's address is not known yet"}]


def test_only_the_given_host_is_ever_contacted_and_the_paths_are_fixed():
    results, cam = run("all_ok")
    assert sorted(set(cam.requests)) == ["GET / HTTP/1.1", "GET /?action=snapshot HTTP/1.1", "GET /?action=stream HTTP/1.0",
                                         "GET /?action=stream HTTP/1.1"]


def test_the_route_reports_for_the_configured_camera_and_cannot_be_used_to_scan(monkeypatch):
    async def go():
        async with FakeCamera("snapshot_only") as cam:
            import httpx
            s = Settings(mock=True, poll_seconds=60)
            b = MockBackend(s)
            b.camera_url = f"http://127.0.0.1:{cam.port}/?action=stream"
            app = create_app(s, b)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:
                first = await c.get("/api/camera/diagnose")
                again = await c.get("/api/camera/diagnose")                                     # straight away: refused
                odd = await c.get("/api/camera/diagnose", params={"host": "169.254.169.254", "port": 80})   # parameters are ignored
            return first, again, odd, cam
    first, again, odd, cam = asyncio.run(go())
    assert first.status_code == 200 and first.json()["host"] == "127.0.0.1"
    assert {r["test"]: r["ok"] for r in first.json()["results"]}["Single picture"] is True
    assert again.status_code == 429 and odd.status_code == 429
    assert all("169.254" not in line for line in cam.requests)


def test_the_page_has_the_test_button_and_shows_each_result():
    html = (ROOT / "ad5x_monitor/ffdash/static/index.html").read_text(encoding="utf-8")
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    assert 'id="cam-test"' in html and 'id="cam-diag"' in html
    assert 'api("api/camera/diagnose")' in js and "r.ok ? \"✓\" : \"✗\"" in js and "button.disabled = true" in js
