"""Live video that works behind Home Assistant's panel: the page cuts the pictures out of the stream itself."""
import asyncio
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from aiohttp import web
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.camerahub import CameraHub  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import CSP, create_app  # noqa: E402

ROOT = Path(__file__).parent.parent
STATIC = ROOT / "ad5x_monitor" / "ffdash" / "static"
JS = (STATIC / "app.js").read_text(encoding="utf-8")
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")


def picture(n, size=900):
    body = bytes([n % 250 + 1]) * (size - 6)
    return b"\xff\xd8\xff\xe0" + body + b"\xff\xd9"


class SlowCamera:
    """A one-viewer camera in the printer's own format (its boundary, no Content-Length), with pictures that differ in size."""

    async def __aenter__(self):
        async def handle(request):
            resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace;boundary=boundarydonotcross"})
            await resp.prepare(request)
            try:
                for n in range(60):
                    await resp.write(b"--boundarydonotcross\r\nContent-Type: image/jpeg\r\n\r\n" + picture(n, 700 + n * 37) + b"\r\n")
                    await asyncio.sleep(0.005)
                await asyncio.sleep(5)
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


# ---------------------------------------------------------------- the stream and the page agree


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_page_cuts_the_servers_real_stream_into_whole_pictures_however_the_network_chops_it(tmp_path):
    async def collect():
        async with SlowCamera() as cam:
            hub = CameraHub()
            ctype, stream = await hub.attach(cam.url)
            data, count = b"", 0
            async for chunk in stream:
                data += chunk
                count += 1
                if count >= 25:
                    break
            await stream.aclose()
            return ctype, data
    ctype, data = asyncio.run(collect())
    assert ctype.startswith("multipart/x-mixed-replace") and data.startswith(b"--ffdashframe\r\n")
    # What the page should find: every picture the server cut out and sent (their bytes are the same ones the camera made).
    parts = re.split(rb"\r\n--ffdashframe\r\n", b"\r\n" + data.rstrip(b"\r\n"))
    pictures = []
    for blob in data.split(b"--ffdashframe\r\n")[1:]:
        head, _, rest = blob.partition(b"\r\n\r\n")
        size = int(re.search(rb"Content-Length: (\d+)", head).group(1))
        assert rest[size:size + 2] == b"\r\n" and rest[:2] == b"\xff\xd8" and rest[size - 2:size] == b"\xff\xd9"
        pictures.append(rest[:size])
    assert len(pictures) >= 10 and len(set(hashlib.sha256(p).hexdigest() for p in pictures)) == len(pictures)
    (tmp_path / "stream.bin").write_bytes(data)
    (tmp_path / "expected.json").write_text(json.dumps([hashlib.sha256(p).hexdigest() for p in pictures]))
    r = subprocess.run([NODE, str(ROOT / "tests/js/live_stream_check.js"), str(STATIC / "app.js"), str(tmp_path / "stream.bin"), str(tmp_path / "expected.json")],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "live stream ok" in r.stdout and len(parts) >= 2


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_picture_cutter_handles_odd_and_hostile_input():
    r = subprocess.run([NODE, str(ROOT / "tests/js/live_parser_check.js"), str(STATIC / "app.js")], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "live parser ok" in r.stdout


def test_the_player_never_reads_the_header_that_home_assistant_strips():
    play = JS[JS.index("function startLive()"): JS.index("function liveEnded(live)")]
    assert "headers" not in play and "content-type" not in play.lower() and "boundary" not in play.lower()
    parser = JS[JS.index("function livePictures(buf)"): JS.index("// </livestream>")]
    assert "headers" not in parser and "boundary" not in parser.lower()                      # the pictures are found from the bytes alone


# ---------------------------------------------------------------- how the page plays it


def test_the_page_may_show_the_pictures_it_makes_but_nothing_else_is_loosened():
    assert "img-src 'self' data: blob;" not in CSP and "img-src 'self' data: blob:;" in CSP
    for directive in ("default-src 'none'", "script-src 'self'", "style-src 'self'", "connect-src 'self'", "form-action 'self'", "base-uri 'none'"):
        assert directive in CSP
    assert "blob:" not in CSP.replace("img-src 'self' data: blob:;", "")                    # blob: is allowed for images only
    s = Settings(mock=True, poll_seconds=60)
    with TestClient(create_app(s, MockBackend(s)), base_url="http://localhost") as c:
        assert "img-src 'self' data: blob:;" in c.get("/").headers["content-security-policy"]


def test_the_page_plays_the_stream_with_fetch_and_cleans_up_after_itself():
    play = JS[JS.index("function stopLive()"): JS.index("function setupCamera(st)")]
    for needle in ('fetch("api/camera", { credentials: "same-origin", signal: live.ctrl.signal })', "res.body.getReader()", "livePictures(joined)",
                   "URL.createObjectURL(new Blob([jpeg], { type: \"image/jpeg\" }))", "URL.revokeObjectURL(old)", "URL.revokeObjectURL(live.url)",
                   "live.ctrl.abort()", "show(got.frames[got.frames.length - 1])", "if (camera.live !== live) return;", "Date.now() - live.began > 20000 && live.pictures > 20", "liveFailed()"):
        assert needle in play, needle
    setup = JS[JS.index("function setupCamera(st)"): JS.index("document.addEventListener(\"visibilitychange\"")]
    assert "if (want && !camera.live) startLive();" in setup and "if (!want && camera.live) stopLive();" in setup and "!document.hidden" in setup
    assert 'img.src = "api/camera"' not in JS                                                # the browser's own reader is no longer used for live video


def test_when_live_video_fails_the_page_asks_once_then_shows_refreshing_pictures_with_an_explanation_and_no_buttons():
    failed = JS[JS.index("async function liveFailed()"): JS.index('$("cam").addEventListener("error"')]
    assert failed.index("camera.asked = true") < failed.index("startSnapshots()")
    note = JS[JS.index("function showCameraNote("): JS.index("function startSnapshots()")]
    assert '$("cam-test").hidden = !withButtons; $("cam-retry").hidden = !withButtons;' in note
    snaps = JS[JS.index("function startSnapshots()"): JS.index("function stopSnapshots()")]
    assert "Live video could not be played here" in snaps and "Home Assistant's panel is known to cut live video off" in snaps
    assert "8788" in snaps and ", false);" in snaps                                              # explains why, points to the live address, and shows no buttons
    assert "cameraWhy()" not in snaps and "api/camera/check" not in snaps                         # no probing of the camera before falling back
    hard = JS[JS.index('$("cam").addEventListener("error"'): JS.index('$("cam-test").addEventListener')]
    assert 'showCameraNote((await cameraWhy()) || "The camera did not send a picture.", true);' in hard      # with no picture at all, the troubleshooting buttons stay
    assert 'id="cam-retry"' in HTML and 'id="cam-test"' in HTML


def test_a_bad_live_picture_does_not_count_as_a_failure():
    err = JS[JS.index('$("cam").addEventListener("error"'): JS.index('$("cam-test").addEventListener')]
    assert "if (!camera.snapshots) return;" in err
