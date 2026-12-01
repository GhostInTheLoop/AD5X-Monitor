"""File-list pictures: remembered, fetched a few at a time, and without re-listing the printer's files for each one."""
import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

import ffdash.server as server_mod  # noqa: E402
from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402

ROOT = Path(__file__).parent.parent
PNG = MockBackend(Settings(mock=True))._files and None


class Counting(MockBackend):
    """A backend that counts how the printer would be used."""

    def __init__(self):
        super().__init__(Settings(mock=True))
        self.thumb_calls, self.list_calls, self.inflight, self.max_inflight, self.delay, self.fail = [], 0, 0, 0, 0.0, 0

    async def files(self):
        self.list_calls += 1
        return self._files

    async def thumbnail(self, name):
        self.thumb_calls.append(name)
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            await asyncio.sleep(self.delay)
            if self.fail:
                self.fail -= 1
                raise RuntimeError("printer refused")
            return await super().thumbnail(name)
        finally:
            self.inflight -= 1


def run(coro_fn, backend=None):
    backend = backend or Counting()
    app = create_app(Settings(mock=True, poll_seconds=60), backend)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as c:
            return await coro_fn(c, backend)
    return asyncio.run(go())


def test_a_picture_is_fetched_once_and_then_remembered():
    async def go(c, b):
        r1 = await c.get("/api/files/thumb", params={"name": "benchy_4color.gcode"})
        r2 = await c.get("/api/files/thumb", params={"name": "benchy_4color.gcode"})
        return r1, r2, b
    r1, r2, b = run(go)
    assert r1.status_code == r2.status_code == 200 and r1.content == r2.content and r1.headers["content-type"] == "image/png"
    assert b.thumb_calls == ["benchy_4color.gcode"]                                # the printer was asked once


def test_the_printers_file_list_is_not_re_read_for_every_picture():
    async def go(c, b):
        for f in b._files:
            await c.get("/api/files/thumb", params={"name": f["name"]})
        return b
    b = run(go)
    assert b.list_calls == 0 and len(b.thumb_calls) == 3


def test_only_names_the_printer_listed_are_forwarded_but_a_new_file_is_found():
    class Stale(Counting):
        def __init__(self):
            super().__init__()
            self.cached = [dict(self._files[0])]                                    # what the page last saw

        def known_files(self):
            return self.cached

    async def go(c, b):
        bad = [await c.get("/api/files/thumb", params={"name": n}) for n in ("../etc/passwd", "nope.gcode", "")]
        fresh = await c.get("/api/files/thumb", params={"name": b._files[1]["name"]})   # listed by the printer, not yet in the cache
        return bad, fresh, b
    bad, fresh, b = run(go, Stale())
    assert [r.status_code for r in bad] == [404, 404, 404]
    assert b.thumb_calls == [b._files[1]["name"]] and fresh.status_code == 200 and b.list_calls >= 1


def test_at_most_a_few_pictures_are_requested_from_the_printer_at_once():
    b = Counting()
    b.delay = 0.05
    b._files = [{"name": f"f{i}.gcode", "print_time_s": 1, "weight_g": 1, "multicolor": False, "tools": []} for i in range(12)]

    async def go(c, b):
        return await asyncio.gather(*[c.get("/api/files/thumb", params={"name": f"f{i}.gcode"}) for i in range(12)])
    rs = run(go, b)
    assert all(r.status_code == 200 for r in rs) and len(b.thumb_calls) == 12
    assert b.max_inflight == server_mod.THUMB_PARALLEL == 2


def test_simultaneous_requests_for_one_picture_ask_the_printer_once():
    b = Counting()
    b.delay = 0.05

    async def go(c, b):
        return await asyncio.gather(*[c.get("/api/files/thumb", params={"name": "benchy_4color.gcode"}) for _ in range(6)])
    rs = run(go, b)
    assert all(r.status_code == 200 for r in rs) and b.thumb_calls == ["benchy_4color.gcode"]


def test_a_refusal_is_reported_not_remembered_and_works_next_time():
    b = Counting()
    b.fail = 1

    async def go(c, b):
        first = await c.get("/api/files/thumb", params={"name": "benchy_4color.gcode"})
        second = await c.get("/api/files/thumb", params={"name": "benchy_4color.gcode"})
        return first, second
    first, second = run(go, b)
    assert first.status_code == 503 and second.status_code == 200 and len(b.thumb_calls) == 2


def test_a_missing_picture_is_a_404_and_is_not_remembered():
    class NoPic(Counting):
        async def thumbnail(self, name):
            self.thumb_calls.append(name)
            return b"not an image"

    async def go(c, b):
        return [await c.get("/api/files/thumb", params={"name": "benchy_4color.gcode"}) for _ in range(2)]
    rs = run(go, NoPic())
    assert [r.status_code for r in rs] == [404, 404]


def test_pictures_expire_and_the_cache_is_bounded(monkeypatch):
    b = Counting()
    monkeypatch.setattr(server_mod, "THUMB_TTL_S", 0.0)

    async def go(c, b):
        for _ in range(2):
            await c.get("/api/files/thumb", params={"name": "benchy_4color.gcode"})
        return b
    assert len(run(go, b).thumb_calls) == 2                                          # expired at once: fetched again
    monkeypatch.setattr(server_mod, "THUMB_TTL_S", 600.0)
    monkeypatch.setattr(server_mod, "THUMB_KEPT", 3)
    b2 = Counting()
    b2._files = [{"name": f"f{i}.gcode", "print_time_s": 1, "weight_g": 1, "multicolor": False, "tools": []} for i in range(6)]

    async def go2(c, b):
        for i in range(6):
            await c.get("/api/files/thumb", params={"name": f"f{i}.gcode"})
        await c.get("/api/files/thumb", params={"name": "f0.gcode"})                  # pushed out by newer ones: fetched again
        await c.get("/api/files/thumb", params={"name": "f5.gcode"})                  # still remembered
        return b
    assert len(run(go2, b2).thumb_calls) == 7


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_retries_a_refused_picture_once_and_then_gives_up():
    r = subprocess.run(["node", str(ROOT / "tests/js/thumb_retry_check.js"), str(ROOT / "ad5x_monitor/ffdash/static/app.js")],
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "retry logic ok" in r.stdout
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    assert "onThumbError(img, thumbUrl, setTimeout)" in js                          # and the list really uses it
