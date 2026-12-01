"""A camera picture of how each print ended."""
import asyncio
import sys
import time
from pathlib import Path

import pytest
from aiohttp import web
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

import ffdash.snapshot as snap  # noqa: E402
import ffdash.store as store_mod  # noqa: E402
from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.events import Notifier  # noqa: E402
from ffdash.jobs import JobTracker  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.snapshot import capture_jpeg, first_frame  # noqa: E402
from ffdash.store import DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
T = 1_800_000_000
JPEG = b"\xff\xd8\xff\xe0" + b"\x01" * 400 + b"\xff\xd9"
JPEG2 = b"\xff\xd8\xff\xe0" + b"\x02" * 500 + b"\xff\xd9"


class Camera:
    """A fake printer camera. mode: mjpeg, jpeg, stall, huge, garbage, notfound."""

    def __init__(self, mode="mjpeg"):
        self.mode, self.hits, self.sent = mode, 0, 0

    async def __aenter__(self):
        async def handle(request):
            self.hits += 1
            if self.mode == "notfound":
                return web.Response(status=404)
            if self.mode == "jpeg":
                return web.Response(body=JPEG, content_type="image/jpeg")
            resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=frame"})
            await resp.prepare(request)
            try:
                if self.mode == "mjpeg":
                    for frame in (JPEG, JPEG2):
                        await resp.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(frame) + frame + b"\r\n")
                        await asyncio.sleep(0.02)
                    await asyncio.sleep(2)
                elif self.mode == "stall":
                    await resp.write(b"--frame\r\n\r\n" + JPEG[:100])                  # a frame that never completes
                    await asyncio.sleep(2)
                elif self.mode == "huge":
                    await resp.write(b"--frame\r\n\r\n" + b"\xff\xd8\xff\xe0" + b"\x00" * (snap.MAX_FRAME + 10) + b"\xff\xd9")
                elif self.mode == "garbage":
                    for _ in range(5000):                                                # endless as far as the client is concerned
                        await resp.write(b"not a picture " * 100)
                        self.sent += 1400
                        await asyncio.sleep(0.0005)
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


def grab(mode, **patches):
    async def go():
        async with Camera(mode) as cam:
            return await capture_jpeg(cam.url), cam
    return asyncio.run(go())


# ---------------------------------------------------------------- cutting a frame out of a stream


def test_first_frame_finds_a_complete_picture_only():
    assert first_frame(b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + JPEG + b"\r\n--frame") == JPEG
    assert first_frame(JPEG + JPEG2) == JPEG                                             # the first one
    assert first_frame(JPEG[:200]) is None and first_frame(b"") is None and first_frame(b"no picture here") is None
    assert first_frame(b"\xff\xd8\xff\xff\xd9" + JPEG) == JPEG                           # a stray marker pair is not a frame
    assert first_frame(b"\xff\xd9" + JPEG) == JPEG                                       # an end marker before any start is ignored
    assert first_frame(JPEG[:150] + b"") is None and first_frame(JPEG[:150] + JPEG[150:]) == JPEG    # a frame split in two chunks


# ---------------------------------------------------------------- reading one frame from a camera


def test_a_picture_is_taken_from_a_stream_and_from_a_single_jpeg():
    got, cam = grab("mjpeg")
    assert got == JPEG and cam.hits == 1
    assert grab("jpeg")[0] == JPEG


def timed(mode):
    async def go():
        async with Camera(mode) as cam:
            t0 = time.monotonic()
            got = await capture_jpeg(cam.url)
            return got, time.monotonic() - t0, cam
    return asyncio.run(go())


def test_a_frame_that_never_completes_is_abandoned_on_time(monkeypatch):
    monkeypatch.setattr(snap, "TOTAL_SECONDS", 0.5)
    got, took, _ = timed("stall")                                                        # the camera holds the stream open for 2 s
    assert got is None and took < 1.5


def test_an_oversize_frame_is_read_but_not_kept():
    got, _, cam = timed("huge")                                                          # default limits: the whole frame arrives, then is refused
    assert got is None and cam.hits == 1


def test_a_stream_that_never_contains_a_picture_is_read_only_up_to_a_limit(monkeypatch):
    monkeypatch.setattr(snap, "MAX_READ", 20000)
    got, took, cam = timed("garbage")
    assert got is None and cam.sent < 1_000_000                                          # stopped reading long before the 7 MB it could send


def test_other_problems_give_no_picture_and_never_raise():
    assert grab("notfound")[0] is None
    assert asyncio.run(capture_jpeg("http://127.0.0.1:9/?action=stream")) is None        # nothing listening
    assert asyncio.run(capture_jpeg("")) is None
    assert asyncio.run(capture_jpeg("not a url")) is None


# ---------------------------------------------------------------- keeping the pictures


def test_pictures_are_saved_loaded_and_the_oldest_are_dropped(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "SNAPSHOTS_KEPT", 3)
    s = DataStore(tmp_path)
    for i in range(5):
        s.save_snapshot(T + i, JPEG + bytes([i]))
        time.sleep(0.02)                                                                 # real, increasing file times
    assert [s.has_snapshot(T + i) for i in range(5)] == [False, False, True, True, True]
    assert s.load_snapshot(T + 4).endswith(bytes([4])) and s.load_snapshot(T) is None
    assert oct((tmp_path / "snapshots" / f"{T + 4}.jpg").stat().st_mode & 0o777) == "0o600"
    s.clear_prints()
    assert not list((tmp_path / "snapshots").glob("*.jpg")) and not s.has_snapshot(T + 4)


def test_only_sane_timestamps_are_ever_used_as_file_names(tmp_path):
    s = DataStore(tmp_path)
    for bad in (None, "1800000000", "../x", True, -5, 0, float("nan"), 10 ** 12, [1], {"a": 1}, "", "1.jpg"):
        s.save_snapshot(bad, JPEG)
        assert s.has_snapshot(bad) is False and s.load_snapshot(bad) is None
    assert not (tmp_path / "snapshots").exists() or not list((tmp_path / "snapshots").iterdir())
    s.save_snapshot(float(T) + 0.9, JPEG)                                                # a float time is used as its whole second
    assert s.has_snapshot(T) and (tmp_path / "snapshots" / f"{T}.jpg").is_file()
    s.save_snapshot(T + 1, b"")
    assert not s.has_snapshot(T + 1)                                                     # nothing to save


def test_without_a_data_folder_a_few_pictures_are_kept_in_memory():
    s = DataStore(None)
    for i in range(14):
        s.save_snapshot(T + i, JPEG)
    assert sum(s.has_snapshot(T + i) for i in range(14)) == 10 and s.has_snapshot(T + 13) and not s.has_snapshot(T)


def test_history_items_say_whether_they_have_a_picture():
    s = DataStore(None)
    s.add_print({"ended": T, "file": "a", "result": "finished"})
    s.add_print({"ended": T + 5, "file": "b", "result": "finished"})
    s.save_snapshot(T + 5, JPEG)
    flags = {r["file"]: r["snapshot"] for r in s.prints()["items"]}
    assert flags == {"a": False, "b": True}


# ---------------------------------------------------------------- when a print ends


def feed(tracker, states):
    base = {"connected": True, "file": "a.gcode", "updated_at": T, "name": "AD5X"}
    for state in states:
        tracker.process({**base, "state": state, "progress": 50, "elapsed_s": 600})


def test_an_ended_print_asks_for_a_picture_with_its_history_record():
    async def go():
        got = []

        async def want(rec):
            got.append(rec)

        tracker = JobTracker(Notifier(""), DataStore(None), snapshot=want)
        feed(tracker, ["ready", "printing", "completed"])
        await asyncio.sleep(0.05)
        return got
    got = asyncio.run(go())
    assert len(got) == 1 and got[0]["file"] == "a.gcode" and got[0]["result"] == "finished" and got[0]["ended"] > 0


def test_a_failing_picture_never_breaks_the_job_tracking():
    async def go():
        async def boom(rec):
            raise RuntimeError("camera exploded")

        store = DataStore(None)
        tracker = JobTracker(Notifier(""), store, snapshot=boom)
        feed(tracker, ["ready", "printing", "completed"])
        await asyncio.sleep(0.05)
        return store.prints()["totals"]["count"]
    assert asyncio.run(go()) == 1                                                        # the print was still recorded


def test_the_backend_takes_the_picture_only_when_there_is_a_camera():
    async def go():
        async with Camera("mjpeg") as cam:
            b = MockBackend(Settings(mock=True))
            await b._take_snapshot({"ended": T})                                         # no camera configured
            none_yet = b._store.has_snapshot(T)
            b.camera_url = cam.url
            await b._take_snapshot({"ended": T})
            await b._take_snapshot({"file": "no end time"})                              # nothing to name it by
            return none_yet, b._store.load_snapshot(T), cam.hits
    none_yet, data, hits = asyncio.run(go())
    assert none_yet is False and data == JPEG and hits == 1


# ---------------------------------------------------------------- the page and the API


def test_the_picture_is_served_as_a_jpeg_and_only_for_real_prints():
    s = Settings(mock=True, poll_seconds=60)
    b = MockBackend(s)
    b._store.add_print({"ended": T, "file": "a", "result": "finished"})
    b._store.save_snapshot(T, JPEG)
    b._store.save_snapshot(T + 1, b"<html>not a jpeg</html>")
    with TestClient(create_app(s, b), base_url="http://localhost") as c:
        r = c.get(f"/api/prints/snapshot/{T}")
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and r.content == JPEG and r.headers["x-content-type-options"] == "nosniff"
        assert c.get(f"/api/prints/snapshot/{T + 9}").status_code == 404
        assert c.get(f"/api/prints/snapshot/{T + 1}").status_code == 404                 # something stored that is not a JPEG is never served
        for bad in ("abc", "..%2Fx", "1.5", "-1", "99999999999999999999"):
            assert c.get(f"/api/prints/snapshot/{bad}").status_code in (404, 422), bad
        assert c.get("/api/prints").json()["items"][0]["snapshot"] is True


def test_the_history_row_shows_the_picture():
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    assert "r.snapshot ? h(" in js and "api/prints/snapshot/${Number(r.ended) || 0}" in js and 'rel: "noopener noreferrer"' in js and 'target: "_blank"' in js
