import asyncio

import pytest
from aiohttp import web

from ffdash.backend import MockBackend
from ffdash.config import ConfigError, Settings
from ffdash.events import JobEvents, Notifier, validate_webhook_url


def st(state, file="part.gcode", **kw):
    return {"state": state, "file": file, "name": "Shop", "progress": 50, "layer": 5, "total_layers": 10, "elapsed_s": 60, "error_code": "", **kw}


def names(tracker, *states):
    out = []
    for s in states:
        out += [e["event"] for e in tracker.feed(st(s) if isinstance(s, str) else s)]
    return out


def test_full_job_lifecycle():
    t = JobEvents()
    assert names(t, "ready", "ready", "heating", "printing", "printing", "paused", "paused", "printing", "completed", "ready") == [
        "started", "paused", "resumed", "finished"]


def test_cancel_and_failure_and_pausing_transition():
    assert names(JobEvents(), "ready", "printing", "pausing", "paused", "cancelled") == ["started", "paused", "cancelled"]
    t = JobEvents()
    ev = t.feed(st("ready")) + t.feed(st("printing")) + t.feed(st("error", error_code="E0011"))
    assert [e["event"] for e in ev] == ["started", "failed"] and ev[-1]["error_code"] == "E0011"


def test_no_alert_for_a_job_already_running_at_startup_but_alert_when_it_finishes():
    t = JobEvents()
    assert names(t, "printing", "printing") == []
    assert names(t, "completed") == ["finished"]


def test_noise_does_not_create_events():
    t = JobEvents()
    assert names(t, "ready", "unknown", "busy", "ready", "completed", "ready", "cancelled") == []  # nothing was active
    t = JobEvents()
    assert names(t, "ready", "printing", "busy", "unknown", "printing") == ["started"]


def test_payload_carries_file_and_progress():
    t = JobEvents()
    t.feed(st("ready", file="")); t.feed(st("printing", file="benchy.gcode"))
    ev = t.feed(st("completed", file=""))[0]  # the printer clears the file name when done; the tracker remembers it
    assert ev["file"] == "benchy.gcode" and ev["printer"] == "Shop" and ev["progress"] == 50 and "time" in ev


def test_webhook_url_validation():
    assert validate_webhook_url("") == ""
    assert validate_webhook_url("http://homeassistant:8123/api/webhook/abc12345") .startswith("http://")
    for bad in ("ftp://x/y", "javascript:alert(1)", "http://user:pw@host/x", "not a url", "http://"):
        with pytest.raises(ValueError):
            validate_webhook_url(bad)
    with pytest.raises(ConfigError):
        Settings(mock=True, webhook_url="ftp://x").validate()


def test_addon_webhook_id_becomes_internal_url_and_is_validated():
    import run

    env = run.env_from_options({"check_code": "12345678", "webhook_id": "my-hook_12345"})
    assert env["FF_WEBHOOK_URL"] == "http://homeassistant:8123/api/webhook/my-hook_12345"
    assert run.env_from_options({"check_code": "12345678"})["FF_WEBHOOK_URL"] == ""
    for bad in ("../../etc", "short", "has space 12345", "x" * 200, "id/with/slash1"):
        with pytest.raises(SystemExit):
            run.env_from_options({"check_code": "12345678", "webhook_id": bad})


async def receiver(fail_first=0):
    got, hits = [], {"n": 0}

    async def handle(req):
        hits["n"] += 1
        if hits["n"] <= fail_first:
            return web.Response(status=500)
        got.append(await req.json())
        return web.Response(status=200)

    app = web.Application(); app.router.add_post("/hook", handle)
    runner = web.AppRunner(app); await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
    return runner, f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/hook", got


def test_notifier_delivers_retries_once_and_never_raises(caplog):
    async def go():
        runner, url, got = await receiver(fail_first=1)
        try:
            ok = await Notifier(url).send({"event": "finished"})
            bad = await Notifier("http://127.0.0.1:1/none").send({"event": "finished"})
            return ok, bad, got
        finally:
            await runner.cleanup()

    ok, bad, got = asyncio.run(go())
    assert ok and got == [{"event": "finished"}]   # first attempt got a 500, the retry succeeded
    assert bad is False                            # unreachable receiver: logged, not raised
    assert "127.0.0.1:1" not in caplog.text        # the URL (which may hold a secret ID) is never logged


def test_end_to_end_with_the_mock_printer():
    async def go():
        runner, url, got = await receiver()
        s = Settings(mock=True, poll_seconds=0.05, webhook_url=url)
        b = MockBackend(s)
        await b.start()
        try:
            await asyncio.sleep(0.2)            # baseline: the mock starts mid-print, so no "started"
            await b.pause(); await asyncio.sleep(0.3)
            await b.resume(); await asyncio.sleep(0.3)
            await b.cancel(); await asyncio.sleep(0.4)
        finally:
            await b.stop(); await runner.cleanup()
        return [e["event"] for e in got], got

    events, got = asyncio.run(go())
    assert events == ["paused", "resumed", "cancelled", "cooled"]                  # the mock bed cools after the cancel
    assert all(e["file"] == "benchy_4color.gcode" for e in got)
    assert got[-1]["bed_c"] <= 40 and got[-1]["below_c"] == 40
