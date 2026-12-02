"""When live video will not play, a picture refreshed about three times a second from the same single camera connection."""
import asyncio
import sys
from pathlib import Path

import httpx
import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.camerahub import CameraHub, CameraUnavailable  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402

ROOT = Path(__file__).parent.parent


def frame(n):
    return b"\xff\xd8\xff\xe0" + bytes([n % 250 + 1]) * 400 + b"\xff\xd9"


class Cam:
    """A one-viewer fake camera: a second connection while one is open is hung up on."""

    def __init__(self, mode="stream"):
        self.mode, self.connections, self.open, self.rejected = mode, 0, 0, 0

    async def __aenter__(self):
        async def handle(request):
            self.connections += 1
            if self.open >= 1:
                self.rejected += 1
                request.transport.close()
                return web.Response(status=200)
            if self.mode == "notfound":
                return web.Response(status=404)
            resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace;boundary=boundarydonotcross"})
            await resp.prepare(request)
            self.open += 1
            try:
                n = 0
                while True:
                    await resp.write(b"--boundarydonotcross\r\nContent-Type: image/jpeg\r\n\r\n" + frame(n) + b"\r\n")
                    n += 1
                    await asyncio.sleep(0.01)
            except (ConnectionResetError, asyncio.CancelledError):
                pass
            finally:
                self.open -= 1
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


async def settle(cond, tries=150):
    for _ in range(tries):
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


def test_repeated_picture_requests_use_one_camera_connection_and_return_real_jpegs():
    async def go():
        async with Cam() as cam:
            hub = CameraHub()
            pictures = [await hub.frame(cam.url) for _ in range(12)]
            await asyncio.sleep(0.2)
            pictures.append(await hub.frame(cam.url))
            return pictures, cam.connections, cam.rejected, cam.open
    pictures, connections, rejected, still_open = asyncio.run(go())
    assert all(p.startswith(b"\xff\xd8\xff") and p.endswith(b"\xff\xd9") and len(p) == 406 for p in pictures)
    assert len({p for p in pictures}) > 1                                                         # the picture really does change
    assert connections == 1 and rejected == 0 and still_open == 1


def test_the_camera_is_let_go_once_nobody_asks_for_pictures_any_more():
    async def go():
        async with Cam() as cam:
            hub = CameraHub(lease_seconds=0.3)
            await hub.frame(cam.url)
            busy = cam.open
            freed = await settle(lambda: cam.open == 0 and not hub.active)
            await hub.frame(cam.url)                                                              # asked again later: reopened
            return busy, freed, cam.connections
    busy, freed, connections = asyncio.run(go())
    assert busy == 1 and freed is True and connections == 2


def test_picture_requests_and_live_viewers_share_the_one_connection_and_neither_ends_the_other():
    async def go():
        async with Cam() as cam:
            hub = CameraHub(lease_seconds=0.4)
            _, stream = await hub.attach(cam.url)
            got = []
            async for chunk in stream:
                got.append(chunk)
                if len(got) >= 3:
                    break
            snapshot = await hub.frame(cam.url)                                                    # while someone is watching live
            await stream.aclose()                                                                  # the live viewer leaves...
            await asyncio.sleep(0.1)
            still_open = (cam.open, hub.active)                                                    # ...but pictures were just asked for: stays open
            freed = await settle(lambda: cam.open == 0)
            return snapshot, cam.connections, cam.rejected, still_open, freed
    snapshot, connections, rejected, still_open, freed = asyncio.run(go())
    assert snapshot.endswith(b"\xff\xd9") and connections == 1 and rejected == 0 and still_open == (1, True) and freed is True


def test_a_camera_that_cannot_be_read_is_a_plain_reason_and_leaves_nothing_behind():
    async def go():
        async with Cam("notfound") as cam:
            hub = CameraHub()
            with pytest.raises(CameraUnavailable) as e:
                await hub.frame(cam.url)
            return e.value.reason, hub.active, hub._task
    reason, active, task = asyncio.run(go())
    assert reason == "The camera answered with HTTP 404" and active is False and task is None


def test_a_camera_that_opens_the_stream_but_sends_no_picture_is_reported_not_waited_for_forever():
    async def go():
        async def handle(request):
            resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace;boundary=b"})
            await resp.prepare(request)
            await asyncio.sleep(5)                                                                # headers only, never a picture
            return resp
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handle)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
        hub = CameraHub()
        began = asyncio.get_running_loop().time()
        try:
            with pytest.raises(CameraUnavailable) as e:
                await hub.frame(url, wait=0.5)
            return e.value.reason, asyncio.get_running_loop().time() - began
        finally:
            hub._stop()
            await runner.cleanup()
    reason, took = asyncio.run(go())
    assert reason == "The camera did not send a picture in time" and took < 2.5


def test_what_happened_to_the_last_live_viewer_is_recorded():
    async def go():
        async with Cam() as cam:
            hub = CameraHub()
            assert hub.last_viewer is None
            _, stream = await hub.attach(cam.url)
            n = 0
            async for _ in stream:
                n += 1
                if n >= 20:
                    break
            await stream.aclose()
            return hub.last_viewer
    v = asyncio.run(go())
    assert v["ended_by"] == "viewer" and v["seconds"] >= 0 and v["kilobytes"] >= 0 and set(v) == {"seconds", "kilobytes", "ended_by"}


def test_when_the_camera_ends_the_stream_the_record_says_the_camera_did():
    async def go():
        async def handle(request):
            resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace;boundary=b"})
            await resp.prepare(request)
            await resp.write(b"--b\r\n\r\n" + frame(1) + b"\r\n")
            return resp                                                                           # then it ends
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handle)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/"
        hub = CameraHub()
        _, stream = await hub.attach(url)
        async for _ in stream:
            pass
        await runner.cleanup()
        return hub.last_viewer
    assert asyncio.run(go())["ended_by"] == "camera"


# ---------------------------------------------------------------- through the app


def test_the_frame_route_returns_a_jpeg_and_the_check_reports_the_last_viewer():
    async def go():
        async with Cam() as cam:
            s = Settings(mock=True, poll_seconds=60)
            b = MockBackend(s)
            b.camera_url = cam.url
            app = create_app(s, b)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:
                first = await c.get("/api/camera/frame")
                second = await c.get("/api/camera/frame")
                check = await c.get("/api/camera/check")
                b.camera_url = ""
                none = await c.get("/api/camera/frame")
            return first, second, check, none, cam.connections
    first, second, check, none, connections = asyncio.run(go())
    assert first.status_code == 200 and first.headers["content-type"] == "image/jpeg" and first.content.startswith(b"\xff\xd8\xff")
    assert first.headers["cache-control"] == "no-store" and second.status_code == 200 and connections == 1
    assert check.json()["ok"] is True and "last_viewer" in check.json()
    assert none.status_code == 404


def test_the_page_falls_back_to_a_refreshing_picture_after_two_failures_and_offers_live_video_again():
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    for needle in ("function startSnapshots(why)", 'api/camera/frame?t=" + Date.now()', "startSnapshots(why)", "function stopSnapshots()",
                   "!camera.snapshots", "camera.errors < 3", "the live video ran for", "the camera ended it", "the browser ended it", "stopSnapshots(); $(\"cam\").removeAttribute"):
        assert needle in js, needle


def test_the_camera_check_uses_the_shared_connection_so_it_cannot_collide_with_the_live_view():
    async def go():
        async with Cam() as cam:                                                                  # a camera that turns a second connection away
            s = Settings(mock=True, poll_seconds=60)
            b = MockBackend(s)
            b.camera_url = cam.url
            app = create_app(s, b)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:
                results = [(await c.get("/api/camera/check")).json()["ok"],
                           (await c.get("/api/camera/frame")).status_code,
                           (await c.get("/api/camera/check")).json()["ok"],
                           (await c.get("/api/camera/frame")).status_code]
            return results, cam.connections, cam.rejected
    results, connections, rejected = asyncio.run(go())
    assert results == [True, 200, True, 200] and connections == 1 and rejected == 0


def test_the_check_says_why_when_the_camera_cannot_be_read_and_when_there_is_none():
    async def go():
        import httpx as hx
        out = []
        async with Cam("notfound") as cam:
            s = Settings(mock=True, poll_seconds=60)
            b = MockBackend(s)
            b.camera_url = cam.url
            app = create_app(s, b)
            async with hx.AsyncClient(transport=hx.ASGITransport(app=app), base_url="http://localhost") as c:
                out.append((await c.get("/api/camera/check")).json())
                b.camera_url = ""
                out.append((await c.get("/api/camera/check")).json())
        return out
    bad, none = asyncio.run(go())
    assert bad["ok"] is False and bad["reason"] == "The camera answered with HTTP 404"
    assert none == {"ok": False, "reason": "The printer did not report a camera address", "last_viewer": None}


def test_the_camera_tests_take_the_camera_back_from_pictures_but_leave_a_live_viewer_alone():
    async def go():
        async with Cam() as cam:
            hub = CameraHub(lease_seconds=60)
            await hub.frame(cam.url)                                                              # pictures were just asked for: the hub holds the camera
            assert hub.active
            released = hub.release()
            freed = await settle(lambda: cam.open == 0)
            _, stream = await hub.attach(cam.url)
            keeps = hub.release()                                                                 # a live viewer: not released
            await stream.aclose()
            return released, freed, keeps
    released, freed, keeps = asyncio.run(go())
    assert released is True and freed is True and keeps is False
