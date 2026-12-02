"""A camera picture every few minutes during a print, kept with it and scrubbed through from the history row."""
import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import ConfigError, Settings  # noqa: E402
from ffdash.events import Notifier  # noqa: E402
from ffdash.jobs import JobTracker  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.store import PROGRESS_MAX, PROGRESS_PRINTS, DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
APP_JS = ROOT / "ad5x_monitor" / "ffdash" / "static" / "app.js"
T0 = 1_800_000_000


def jpeg(n=0):
    return b"\xff\xd8\xff\xe0" + bytes([n % 250 + 1]) * 200 + b"\xff\xd9"


def st(state, t, **kw):
    return {"state": state, "updated_at": T0 + t, "file": "part.gcode", "name": "Shop", "progress": 10.0, "layer": 5, "total_layers": 100,
            "elapsed_s": t, "remaining_s": 1000, "error_code": "", "filament": {"weight_g": 8.0}, "station": None, "temps": None, **kw}


class Capture(Notifier):
    def __init__(self):
        super().__init__("http://x/y")

    async def send(self, event):
        return True


class Camera:
    """An async 'take a picture' callable that counts its calls; each picture is different."""

    def __init__(self, fail=None, delay=0.0):
        self.calls, self.fail, self.delay = 0, fail, delay

    async def __call__(self):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise self.fail
        return jpeg(self.calls)


async def settle():
    for _ in range(4):                                                              # a few turns of the event loop: enough for a background task to finish
        await asyncio.sleep(0)


# ---------------------------------------------------------------- the tracker takes the pictures


def test_a_picture_every_interval_while_printing_and_kept_when_the_print_ends(tmp_path):
    async def go():
        ds, cam = DataStore(tmp_path), Camera()
        tr = JobTracker(Capture(), ds, picture=cam, picture_minutes=10)
        tr.process(st("ready", 0))
        tr.process(st("printing", 10))
        for t in range(20, 3600, 20):
            tr.process(st("printing", t))
            await settle()
        assert cam.calls == 5                                                       # at 10 s + 10 min, 20, 30, 40 ... (not at the very start)
        tr.process(st("completed", 3700))
        await settle()
        ended = ds.all_prints()[-1]["ended"]
        times = ds.progress_times(ended)
        assert len(times) == 5 and all(b - a >= 600 for a, b in zip(times, times[1:])) and times[0] >= T0 + 600
        assert ds.load_progress_picture(ended, 1) == jpeg(1) and ds.load_progress_picture(ended, 5) == jpeg(5)
        assert not (tmp_path / "progress" / "current").exists()                      # nothing left waiting
    asyncio.run(go())


def test_nothing_is_taken_when_off_when_not_printing_or_without_a_camera_callable(tmp_path):
    async def go():
        cam = Camera()
        off = JobTracker(Capture(), DataStore(tmp_path / "a"), picture=cam, picture_minutes=0)
        none = JobTracker(Capture(), DataStore(tmp_path / "b"), picture=None, picture_minutes=5)
        idle = JobTracker(Capture(), DataStore(tmp_path / "c"), picture=cam, picture_minutes=5)
        for tr in (off, none):
            tr.process(st("ready", 0))
            for t in range(10, 3000, 50):
                tr.process(st("printing", t))
        for t in range(0, 3000, 50):
            for state in ("ready", "heating", "paused", "completed"):
                idle.process(st(state, t)) if state != "completed" else None
        await settle()
        assert cam.calls == 0
    asyncio.run(go())


def test_a_slow_or_failing_camera_never_stacks_up_or_disturbs_the_print(tmp_path):
    async def go():
        slow = Camera(delay=0.3)
        tr = JobTracker(Capture(), DataStore(tmp_path / "a"), picture=slow, picture_minutes=5)
        tr.process(st("ready", 0))
        for t in range(10, 2000, 10):                                               # many due pictures while the first is still being taken
            tr.process(st("printing", t))
        await asyncio.sleep(0.05)
        assert slow.calls == 1
        await asyncio.sleep(0.4)
        broken = Camera(fail=RuntimeError("camera exploded"))
        tr2 = JobTracker(Capture(), DataStore(tmp_path / "b"), picture=broken, picture_minutes=5)
        tr2.process(st("ready", 0))
        for t in range(10, 1500, 10):
            tr2.process(st("printing", t))
            await settle()
        tr2.process(st("completed", 1600))
        await settle()
        assert broken.calls >= 3 and tr2.store.all_prints()[-1]["result"] == "finished"          # the print was recorded regardless
        assert tr2.store.progress_times(tr2.store.all_prints()[-1]["ended"]) == []
    asyncio.run(go())


def test_a_camera_that_returns_nothing_or_not_a_picture_adds_nothing(tmp_path):
    async def go():
        for answer in (None, b"", b"<html>no</html>"):
            async def cam(answer=answer):
                return answer
            tr = JobTracker(Capture(), DataStore(tmp_path / str(id(answer))), picture=cam, picture_minutes=5)
            tr.process(st("ready", 0))
            for t in range(10, 1500, 10):
                tr.process(st("printing", t))
                await settle()
            assert not (tmp_path / str(id(answer)) / "progress" / "current").exists() or not list((tmp_path / str(id(answer)) / "progress" / "current").iterdir())
    asyncio.run(go())


def test_each_print_keeps_only_its_own_pictures(tmp_path):
    async def go():
        ds, cam = DataStore(tmp_path), Camera()
        tr = JobTracker(Capture(), ds, picture=cam, picture_minutes=5)

        async def one(start, n):
            tr.process(st("ready", start))
            for i in range(n):
                tr.process(st("printing", start + 10 + i * 100))
                await settle()
            return start + 10 + n * 100
        end1 = await one(0, 9)
        tr.process(st("cancelled", end1))
        await settle()
        await asyncio.sleep(1.1)
        end2 = await one(10_000, 8)
        tr.process(st("completed", end2))
        await settle()
        a, b = ds.all_prints()[-2:]
        ta, tb = ds.progress_times(a["ended"]), ds.progress_times(b["ended"])
        assert ta and tb and max(ta) < T0 + 10_000 <= min(tb)
    asyncio.run(go())


def test_a_print_with_a_single_picture_keeps_none(tmp_path):
    async def go():
        ds, cam = DataStore(tmp_path), Camera()
        tr = JobTracker(Capture(), ds, picture=cam, picture_minutes=30)
        tr.process(st("ready", 0))
        for t in range(10, 2200, 50):
            tr.process(st("printing", t))
            await settle()
        tr.process(st("completed", 2300))
        await settle()
        assert cam.calls == 1 and ds.progress_times(ds.all_prints()[-1]["ended"]) == []
        assert not (tmp_path / "progress" / "current").exists()
    asyncio.run(go())


# ---------------------------------------------------------------- the store


def fill_current(ds, n, t0=T0):
    ds.start_progress()
    for i in range(n):
        assert ds.add_progress_picture(t0 + i * 600, jpeg(i))


def test_pictures_are_capped_per_print_and_only_the_newest_prints_keep_theirs(tmp_path):
    ds = DataStore(tmp_path)
    ds.start_progress()
    for i in range(PROGRESS_MAX):
        assert ds.add_progress_picture(T0 + i, jpeg(i))
    assert not ds.add_progress_picture(T0 + 999, jpeg(1))                           # one more than allowed
    assert ds.finish_progress(T0 + 5000) == PROGRESS_MAX and len(ds.progress_times(T0 + 5000)) == PROGRESS_MAX
    import os
    os.utime(tmp_path / "progress" / str(T0 + 5000), (1_000_000_000 - 1, 1_000_000_000 - 1))      # the oldest of them all
    for k in range(PROGRESS_PRINTS + 3):
        fill_current(ds, 3, T0 + 10_000 * (k + 1))
        ds.finish_progress(T0 + 10_000 * (k + 1) + 5000)
        folder = tmp_path / "progress" / str(T0 + 10_000 * (k + 1) + 5000)
        os.utime(folder, (1_000_000_000 + k, 1_000_000_000 + k))
    dirs = [p for p in (tmp_path / "progress").iterdir() if p.name.isdigit()]
    assert len(dirs) == PROGRESS_PRINTS and not ds.progress_times(T0 + 5000)         # the oldest ones are gone


def test_bad_pictures_and_keys_are_refused_and_reading_is_safe(tmp_path):
    ds = DataStore(tmp_path)
    ds.start_progress()
    assert not ds.add_progress_picture(T0, b"") and not ds.add_progress_picture(T0, b"GIF89a....") and not ds.add_progress_picture(0, jpeg())
    assert not ds.add_progress_picture("x", jpeg()) and not ds.add_progress_picture(True, jpeg()) and not ds.add_progress_picture(-5, jpeg())
    assert ds.finish_progress(T0) == 0 and ds.finish_progress("x") == 0 and ds.finish_progress(None) == 0
    fill_current(ds, 3)
    assert ds.finish_progress(T0 + 99) == 3
    assert ds.load_progress_picture(T0 + 99, 0) is None and ds.load_progress_picture(T0 + 99, 4) is None and ds.load_progress_picture(T0 + 99, -1) is None
    assert ds.load_progress_picture(T0 + 99, True) is None and ds.load_progress_picture(T0 + 99, "1") is None and ds.load_progress_picture("../x", 1) is None
    assert ds.load_progress_picture(T0 + 98, 1) is None and ds.progress_times("x") == [] and ds.progress_times(T0 + 98) == []
    (tmp_path / "progress" / str(T0 + 99) / "junk.txt").write_text("x")             # stray files are ignored
    (tmp_path / "progress" / str(T0 + 99) / "9_1.jpg").write_text("x")
    assert len(ds.progress_times(T0 + 99)) == 3


def test_a_new_print_discards_pictures_left_by_one_that_never_finished(tmp_path):
    ds = DataStore(tmp_path)
    fill_current(ds, 4)
    assert len(list((tmp_path / "progress" / "current").iterdir())) == 4
    ds.start_progress()
    assert not (tmp_path / "progress" / "current").exists()


def test_memory_mode_works_and_clear_removes_everything(tmp_path):
    mem = DataStore(None)
    fill_current(mem, 3)
    assert mem.finish_progress(T0 + 1) == 3 and mem.progress_times(T0 + 1) == [T0, T0 + 600, T0 + 1200] and mem.load_progress_picture(T0 + 1, 2) == jpeg(1)
    for k in range(5):
        fill_current(mem, 2)
        mem.finish_progress(T0 + 100 + k)
    assert not mem.progress_times(T0 + 1)                                            # only a few finished prints are kept in memory
    mem.clear_prints()
    assert not mem.progress_times(T0 + 104)
    ds = DataStore(tmp_path)
    fill_current(ds, 3)
    ds.finish_progress(T0 + 1)
    ds.clear_prints()
    assert not (tmp_path / "progress").exists()


# ---------------------------------------------------------------- the setting


def test_the_setting_is_off_by_default_and_kept_within_sensible_bounds():
    for raw, want in (("0", 0), ("", 0), ("-5", 0), ("1", 5), ("4", 5), ("5", 5), ("10", 10), ("120", 120), ("500", 120), ("7.9", 7)):
        s = Settings.from_env({"FF_PROGRESS_MINUTES": raw, "FF_MOCK": "1"})
        assert s.progress_minutes == want, raw
    assert Settings.from_env({"FF_MOCK": "1"}).progress_minutes == 0
    assert Settings().progress_minutes == 0


def test_the_add_on_option_reaches_the_app_and_is_documented():
    import yaml
    cfg = yaml.safe_load((ROOT / "ad5x_monitor" / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["options"]["progress_picture_minutes"] == 0 and cfg["schema"]["progress_picture_minutes"] == "int(0,120)"
    tr = yaml.safe_load((ROOT / "ad5x_monitor" / "translations" / "en.yaml").read_text(encoding="utf-8"))
    assert tr["configuration"]["progress_picture_minutes"]["name"] and "FF_PROGRESS_MINUTES" in (ROOT / "ad5x_monitor" / "run.py").read_text(encoding="utf-8")


# ---------------------------------------------------------------- API and page


def test_the_api_lists_and_serves_the_pictures(tmp_path):
    s = Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path))
    b = MockBackend(s)
    with TestClient(create_app(s, b), base_url="http://localhost") as c:
        for ts in (T0, T0 + 9000):
            b.store.add_print({"ended": ts, "started": ts - 1800, "file": "a.3mf", "result": "finished", "duration_s": 1800, "progress": 100, "filament_g": 1})
        fill_current(b.store, 3)
        b.store.finish_progress(T0)
        items = {i["ended"]: i for i in c.get("/api/prints").json()["items"]}
        assert items[T0]["pictures"] == 3 and items[T0 + 9000]["pictures"] == 0
        assert c.get(f"/api/prints/pictures/{T0}").json() == {"times": [T0, T0 + 600, T0 + 1200]}
        r = c.get(f"/api/prints/pictures/{T0}/2")
        assert r.status_code == 200 and r.content == jpeg(1) and r.headers["content-type"] == "image/jpeg" and r.headers["x-content-type-options"] == "nosniff"
        for bad in (f"/api/prints/pictures/{T0}/0", f"/api/prints/pictures/{T0}/4", f"/api/prints/pictures/{T0 + 9000}/1", f"/api/prints/pictures/{T0 + 9000}",
                    "/api/prints/pictures/-1/1"):
            assert c.get(bad).status_code == 404, bad
        assert c.get("/api/prints/pictures/abc").status_code == 422 and c.get(f"/api/prints/pictures/{T0}/x").status_code == 422
        folder = tmp_path / "progress" / str(T0)
        next(p for p in folder.iterdir() if p.name.startswith("001")).write_bytes(b"<html>not a picture</html>")
        assert c.get(f"/api/prints/pictures/{T0}/1").status_code == 404               # a file that is not really a JPEG is never served


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_scrubs_through_a_prints_pictures():
    r = subprocess.run(["node", str(ROOT / "tests/js/pictures_check.js"), str(APP_JS)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pictures ok" in r.stdout
    js = APP_JS.read_text(encoding="utf-8")
    for needle in ("r.pictures > 1 ?", 'text: "Pictures"', "togglePictures(e.currentTarget.closest", "api/prints/pictures/", 'type: "range"'):
        assert needle in js, needle


# ---------------------------------------------------------------- more checks on the wiring


def test_pictures_left_by_a_print_that_never_finished_do_not_join_the_next_one(tmp_path):
    async def go():
        ds, cam = DataStore(tmp_path), Camera()
        fill_current(ds, 5, T0 - 100_000)                                            # five leftovers from before a crash
        tr = JobTracker(Capture(), ds, picture=cam, picture_minutes=5)
        tr.process(st("ready", 0))
        for t in range(10, 800, 50):
            tr.process(st("printing", t))
            await settle()
        tr.process(st("completed", 900))
        await settle()
        times = ds.progress_times(ds.all_prints()[-1]["ended"])
        assert len(times) == 2 and min(times) >= T0                                  # only this print's own pictures (at +5 and +10 minutes)
    asyncio.run(go())


def test_a_camera_error_is_swallowed_not_left_to_blow_up_a_background_task(tmp_path):
    async def go():
        tr = JobTracker(Capture(), DataStore(tmp_path), picture=Camera(fail=RuntimeError("boom")), picture_minutes=5)
        tr.process(st("ready", 0))
        tr.process(st("printing", 10))
        tr.process(st("printing", 400))
        await settle()
        assert tr._picture_task is not None and tr._picture_task.done() and tr._picture_task.exception() is None
    asyncio.run(go())


@pytest.mark.parametrize("make", [
    lambda **kw: MockBackend(Settings(mock=True, **kw)),
    lambda **kw: __import__("ffdash.backend", fromlist=["RealBackend"]).RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50", **kw)),
], ids=["mock", "real"])
def test_the_backend_passes_the_setting_on_and_takes_pictures_through_the_shared_camera(make):
    from ffdash.camerahub import CameraUnavailable

    async def go():
        on = make(progress_minutes=7)
        assert on._jobs.picture_every == 420 and on._jobs.picture == on._progress_picture
        assert make()._jobs.picture_every == 0
        class Hub:
            def __init__(self, result):
                self.result, self.asked = result, []

            async def frame(self, url, wait=3.0):
                self.asked.append(url)
                if isinstance(self.result, Exception):
                    raise self.result
                return self.result
        on.camera_url = ""
        on.camera_hub = Hub(jpeg(9))
        assert await on._progress_picture() is None and on.camera_hub.asked == []     # no camera: nothing is asked for, and no error
        on.camera_url = "http://cam/?action=stream"
        on.camera_hub = Hub(jpeg(3))
        assert await on._progress_picture() == jpeg(3) and on.camera_hub.asked == ["http://cam/?action=stream"]      # through the shared connection
        on.camera_hub = Hub(CameraUnavailable("busy"))
        assert await on._progress_picture() is None                                  # a busy camera is just a missing picture
    asyncio.run(go())
