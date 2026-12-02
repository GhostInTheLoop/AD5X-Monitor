"""One shared connection to a camera that serves only one viewer at a time."""
import asyncio
import gc
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend, RealBackend  # noqa: E402
from ffdash.camerahub import CameraHub, CameraUnavailable  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.snapshot import split_frame  # noqa: E402

T = 1_800_000_000


def frame(n):
    return b"\xff\xd8\xff\xe0" + bytes([n % 250 + 1]) * 400 + b"\xff\xd9"


class Cam:
    """A fake camera on a real port that counts connections. mode: stream, short (ends after a few pictures), notfound, html, silent."""

    def __init__(self, mode="stream"):
        self.mode, self.connections, self.open = mode, 0, 0

    async def __aenter__(self):
        async def handle(request):
            self.connections += 1
            if self.mode == "notfound":
                return web.Response(status=404)
            if self.mode == "html":
                return web.Response(text="<html>settings</html>", content_type="text/html")
            if self.mode == "silent":
                await asyncio.sleep(10)
                return web.Response(status=200)
            resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace;boundary=boundarydonotcross"})
            await resp.prepare(request)
            self.open += 1
            try:
                n = 0
                while self.mode not in ("short", "stall") or n < 5:
                    await resp.write(b"--boundarydonotcross\r\nContent-Type: image/jpeg\r\n\r\n" + frame(n) + b"\r\n")
                    n += 1
                    await asyncio.sleep(0.005)
                if self.mode == "stall":
                    await asyncio.sleep(30)                                     # five pictures, then nothing more for a long time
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


async def settle(cond, tries=100):
    for _ in range(tries):
        if cond():
            return True
        await asyncio.sleep(0.02)
    return cond()


async def take(stream, n=3):
    got = []
    async for chunk in stream:
        got.append(chunk)
        if len(got) >= n:
            break
    return got


# ---------------------------------------------------------------- one connection for everyone


def test_every_viewer_shares_one_connection_and_a_fourth_is_refused():
    async def go():
        async with Cam() as cam:
            hub = CameraHub(max_viewers=3)
            streams = [(await hub.attach(cam.url))[1] for _ in range(3)]
            got = await asyncio.gather(*[take(s) for s in streams])
            with pytest.raises(CameraUnavailable) as e:
                await hub.attach(cam.url)
            for s in streams:
                await s.aclose()
            return cam.connections, [len(g) for g in got], e.value.status, hub.viewers
    connections, counts, status, viewers = asyncio.run(go())
    assert connections == 1 and counts == [3, 3, 3] and status == 429 and viewers == 0


def test_the_camera_is_let_go_when_the_last_viewer_leaves_and_reopened_for_the_next():
    async def go():
        async with Cam() as cam:
            hub = CameraHub()
            _, a = await hub.attach(cam.url)
            _, b = await hub.attach(cam.url)
            await take(a, 2), await take(b, 2)
            await a.aclose()
            await asyncio.sleep(0.1)
            still = (cam.open, hub.active, hub.viewers)                         # one viewer left: the camera stays open for them
            assert len(await take(b, 2)) == 2
            await b.aclose()
            freed = await settle(lambda: cam.open == 0 and not hub.active)
            _, c = await hub.attach(cam.url)
            await take(c, 1)
            await c.aclose()
            return still, freed, cam.connections
    still, freed, connections = asyncio.run(go())
    assert still == (1, True, 1) and freed is True and connections == 2


def test_a_viewer_that_vanishes_before_reading_does_not_keep_the_camera_open():
    async def go():
        async with Cam() as cam:
            hub = CameraHub()
            _, stream = await hub.attach(cam.url)
            assert hub.viewers == 1 and await settle(lambda: cam.open == 1)
            del stream
            gc.collect()
            return await settle(lambda: cam.open == 0 and hub.viewers == 0)
    assert asyncio.run(go()) is True


def test_a_slow_viewer_neither_holds_up_the_others_nor_grows_without_bound():
    async def go():
        async with Cam() as cam:
            hub = CameraHub(queue_size=8)
            _, idle = await hub.attach(cam.url)                                  # never read
            _, busy = await hub.attach(cam.url)
            got = await asyncio.wait_for(take(busy, 150), 15)
            sizes = [q.qsize() for q in hub._viewers]
            await busy.aclose(), await idle.aclose()
            return len(got), max(sizes)
    n, biggest = asyncio.run(go())
    assert n == 150 and biggest <= 8


# ---------------------------------------------------------------- problems


def test_problems_become_plain_reasons_and_leave_nothing_behind():
    async def go():
        out = []
        for mode in ("notfound", "html", "silent"):
            async with Cam(mode) as cam:
                hub = CameraHub(start_timeout=0.4)
                with pytest.raises(CameraUnavailable) as e:
                    await hub.attach(cam.url)
                out.append((e.value.reason, e.value.status, hub.active, hub.viewers, hub._task))
        hub = CameraHub()
        with pytest.raises(CameraUnavailable) as e:
            await hub.attach("http://127.0.0.1:9/?action=stream")
        out.append((e.value.reason, e.value.status, hub.active, hub.viewers, hub._task))
        async with Cam() as good:                                                  # and the same hub works afterwards
            _, s = await hub.attach(good.url)
            out.append(len(await take(s, 2)))
            await s.aclose()
        return out
    out = asyncio.run(go())
    assert out[0] == ("The camera answered with HTTP 404", 502, False, 0, None)
    assert out[1][0].startswith("The camera answered, but not with a video stream") and out[1][2:] == (False, 0, None)
    assert out[2] == ("The camera did not answer in time", 502, False, 0, None)
    assert out[3][0].startswith("Could not connect to the camera at 127.0.0.1:9") and out[3][2:] == (False, 0, None)
    assert out[4] == 2


def test_when_the_camera_stops_every_stream_ends_and_the_next_viewer_restarts_it():
    async def go():
        async with Cam("short") as cam:
            hub = CameraHub()
            _, a = await hub.attach(cam.url)
            _, b = await hub.attach(cam.url)
            ends = await asyncio.wait_for(asyncio.gather(take(a, 10 ** 6), take(b, 10 ** 6)), 10)      # runs until the camera stops
            await settle(lambda: not hub.active)
            stale = hub.latest_frame()                                                       # the camera stopped by itself: no old picture is offered
            _, c = await hub.attach(cam.url)
            await take(c, 1)
            await c.aclose()
            return [len(e) > 0 for e in ends], cam.connections, stale
    ended, connections, stale = asyncio.run(go())
    assert ended == [True, True] and connections == 2 and stale is None


def test_a_camera_that_stopped_offers_no_old_picture_even_while_a_viewer_has_not_yet_noticed():
    async def go():
        async with Cam("short") as cam:
            hub = CameraHub()
            _, viewer = await hub.attach(cam.url)                                           # attached, but not reading
            stopped = await settle(lambda: not hub.active)
            return stopped, hub.viewers, hub.latest_frame(), hub._frame is not None, viewer
    stopped, viewers, offered, kept_internally, viewer = asyncio.run(go())
    assert stopped and viewers == 1 and kept_internally and offered is None                 # a picture is held, but not offered as current


def test_a_changed_address_ends_the_old_streams_and_opens_the_new_camera():
    async def go():
        async with Cam() as one, Cam() as two:
            hub = CameraHub()
            _, a = await hub.attach(one.url)
            await take(a, 1)
            _, b = await hub.attach(two.url)
            ended = await asyncio.wait_for(take(a, 10 ** 6), 10)                           # a's stream ends: its camera is no longer used
            await take(b, 2)
            await b.aclose()
            return len(ended) >= 0, one.connections, two.connections, await settle(lambda: one.open == 0)
    ok, first, second, freed = asyncio.run(go())
    assert ok and first == 1 and second == 1 and freed is True


# ---------------------------------------------------------------- pictures


def test_the_newest_complete_picture_is_kept_only_while_the_camera_is_watched():
    async def go():
        async with Cam() as cam:
            hub = CameraHub()
            assert hub.latest_frame() is None
            _, s = await hub.attach(cam.url)
            await take(s, 20)
            first = hub.latest_frame()
            await take(s, 60)
            second = hub.latest_frame()
            await s.aclose()
            await settle(lambda: not hub.active)
            return first, second, hub.latest_frame()
    first, second, after = asyncio.run(go())
    for f in (first, second):
        assert f is not None and f.startswith(b"\xff\xd8\xff") and f.endswith(b"\xff\xd9") and len(f) == 406
    assert first != second and after is None


def test_splitting_a_stream_into_pictures():
    f1, f2 = frame(1), frame(2)
    assert split_frame(b"hdr" + f1 + b"mid" + f2) == (f1, b"mid" + f2)
    assert split_frame(f1[:100]) == (None, f1[:100])                                        # not complete yet: keep what arrived
    assert split_frame(b"no picture here") == (None, b"ere")
    assert split_frame(b"\xff\xd8\xff\xff\xd9" + f1) == (f1, b"")                           # a stray marker pair is skipped
    assert split_frame(b"") == (None, b"")


# ---------------------------------------------------------------- in the app


def test_a_snapshot_reuses_the_live_picture_and_the_read_only_view_shares_the_hub():
    async def go():
        async with Cam() as cam:
            s = Settings(mock=True, poll_seconds=60)
            b = MockBackend(s)
            b.camera_url = cam.url
            create_app(s, b)
            hub = b.camera_hub
            ro = Settings(mock=True, poll_seconds=60, read_only=True)
            create_app(ro, b, manage_backend=False)                                         # the read-only view: another app, same backend
            assert b.camera_hub is hub
            _, stream = await hub.attach(cam.url)
            await take(stream, 30)
            await b._take_snapshot({"ended": T})
            reused = b._store.load_snapshot(T), cam.connections
            await stream.aclose()
            await settle(lambda: not hub.active)
            await b._take_snapshot({"ended": T + 1})                                        # nobody watching: it opens its own connection
            return reused, cam.connections, b._store.has_snapshot(T + 1)
    (frame_saved, during), after, saved_alone = asyncio.run(go())
    assert frame_saved is not None and frame_saved.endswith(b"\xff\xd9") and during == 1       # no second connection while somebody watched
    assert after == 2 and saved_alone is True


# ---------------------------------------------------------------- probing less


def test_the_app_stops_probing_the_camera_on_every_poll():
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))
    calls = []

    class Client:
        async def detect_camera_stream(self):
            calls.append(1)
            return "http://192.168.1.50:8080/?action=stream"

    b._client = Client()
    has = SimpleNamespace(has_camera=True, camera_stream_url="")
    none = SimpleNamespace(has_camera=False, camera_stream_url="")

    async def go():
        out = [await b._detect_camera(has) for _ in range(5)]                                 # the printer says it has a camera: never probed
        assert out == [""] * 5 and calls == []
        first = await b._detect_camera(none)
        again = [await b._detect_camera(none) for _ in range(20)]                             # 21 polls, one probe
        assert len(calls) == 1 and first == again[-1] == "http://192.168.1.50:8080/?action=stream"
        b._detected_camera = (first, b._detected_camera[1] - 700)                              # ten minutes later: once more
        await b._detect_camera(none)
        return len(calls)
    assert asyncio.run(go()) == 2


def test_a_failed_probe_is_remembered_too_and_never_raises():
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))
    calls = []

    class Client:
        async def detect_camera_stream(self):
            calls.append(1)
            raise OSError("no route")
    b._client = Client()
    none = SimpleNamespace(has_camera=False, camera_stream_url="")

    async def go():
        return [await b._detect_camera(none) for _ in range(10)]
    assert asyncio.run(go()) == [""] * 10 and len(calls) == 1


# ---------------------------------------------------------------- whole pictures, our own boundary


def parse_parts(blob):
    """Split what a viewer received into pictures, checking every part is complete and its length is exact."""
    out = []
    while blob:
        assert blob.startswith(b"--ffdashframe\r\nContent-Type: image/jpeg\r\nContent-Length: "), blob[:60]
        head, _, rest = blob.partition(b"\r\n\r\n")
        n = int(head.rsplit(b": ", 1)[1])
        assert rest[n:n + 2] == b"\r\n"
        body = rest[:n]
        assert body.startswith(b"\xff\xd8") and body.endswith(b"\xff\xd9") and len(body) == n
        out.append(body)
        blob = rest[n + 2:]
    return out


def test_viewers_get_whole_pictures_with_our_own_boundary_and_exact_length():
    async def go():
        async with Cam() as cam:
            hub = CameraHub()
            ctype, stream = await hub.attach(cam.url)
            assert ctype == "multipart/x-mixed-replace;boundary=ffdashframe"
            parts = await take(stream, 6)
            assert len(parse_parts(b"".join(parts))) == 6
            assert all(p.count(b"--ffdashframe") == 1 for p in parts)           # one picture per read, never a partial or doubled one
            await stream.aclose()
    asyncio.run(go())


def test_a_viewer_joining_late_starts_on_the_newest_picture_at_once():
    async def go():
        async with Cam("stall") as cam:
            hub = CameraHub()
            _, first = await hub.attach(cam.url)
            await take(first, 3)
            assert await settle(lambda: hub.latest_frame() == frame(4))        # all five pictures have arrived; the camera now goes quiet
            _, late = await hub.attach(cam.url)
            got = await asyncio.wait_for(late.__anext__(), 0.5)                 # it gets the newest picture at once; none is coming
            assert parse_parts(got) == [frame(4)]
            await first.aclose()
            await late.aclose()
    asyncio.run(go())


def test_a_camera_that_sends_pictures_in_odd_pieces_still_gives_whole_pictures():
    async def go():
        sent = []

        async def handle(request):
            resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace;boundary=boundarydonotcross"})
            await resp.prepare(request)
            blob = b"".join(b"--boundarydonotcross\r\nContent-Type: image/jpeg\r\n\r\n" + frame(n) + b"\r\n" for n in range(40))
            try:
                for i in range(0, len(blob), 37):                                # tiny, arbitrary pieces cut across every boundary
                    await resp.write(blob[i:i + 37])
                    await asyncio.sleep(0)
                await asyncio.sleep(5)
            except (ConnectionResetError, asyncio.CancelledError):
                pass
            return resp

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handle)
        runner = web.AppRunner(app, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/?action=stream"
        try:
            hub = CameraHub(queue_size=64)
            _, stream = await hub.attach(url)
            parts = await take(stream, 10)
            frames = parse_parts(b"".join(parts))
            assert len(frames) == 10 and all(f in [frame(n) for n in range(40)] for f in frames)
            sent.extend(frames)
            await stream.aclose()
        finally:
            await runner.cleanup()
    asyncio.run(go())


def test_a_slow_viewer_loses_whole_pictures_never_half_of_one():
    async def go():
        async with Cam() as cam:
            hub = CameraHub(queue_size=2)
            _, slow = await hub.attach(cam.url)
            await asyncio.sleep(0.3)                                            # many pictures arrive while this viewer reads nothing
            got = [await slow.__anext__() for _ in range(2)]
            assert len(parse_parts(b"".join(got))) == 2
            await slow.aclose()
    asyncio.run(go())
