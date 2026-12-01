"""Home Assistant entities and events, tested against a fake Home Assistant API over real HTTP."""
import asyncio
import json
import logging
import sys
from pathlib import Path

import pytest
import yaml
from aiohttp import web

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import ConfigError, Settings  # noqa: E402
from ffdash.hass import BACKOFF_S, HomeAssistant, entities  # noqa: E402
from ffdash.jobs import JobTracker  # noqa: E402
from ffdash.events import Notifier  # noqa: E402
from ffdash.store import DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
TOKEN = "SECRET-supervisor-token-123"


class FakeHA:
    """Records every request; answers with a configurable status."""

    def __init__(self, status=200):
        self.status, self.requests = status, []

    async def __aenter__(self):
        async def handle(request):
            body = await request.json() if request.can_read_body else None
            self.requests.append({"method": request.method, "path": request.path, "auth": request.headers.get("Authorization"), "body": body})
            return web.json_response({}, status=self.status)

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        await self.runner.cleanup()

    @property
    def api(self):
        return f"http://127.0.0.1:{self.port}/core/api"

    def states(self):
        return {r["path"].rsplit("/", 1)[1]: r["body"] for r in self.requests if "/states/" in r["path"]}

    def events(self):
        return [(r["path"].rsplit("/", 1)[1], r["body"]) for r in self.requests if "/events/" in r["path"]]


def status(**kw):
    st = MockBackend(Settings(mock=True)).status()
    st.update(kw)
    return st


class Spools:
    def __init__(self, remaining=None):
        self.remaining = remaining

    def in_slot(self, slot):
        return {"name": "DEEPLEE PLA", "remaining_g": self.remaining} if slot == 1 and self.remaining is not None else None


# ---------------------------------------------------------------- what is published


def test_a_printing_job_becomes_sensors():
    st = status(state="printing", progress=42.3, layer=101, total_layers=240, file="benchy.gcode", elapsed_s=1800, remaining_s=2700,
                updated_at=1_800_000_000, connected=True)
    e = entities(st)
    assert e["sensor.ad5x_status"][0] == "printing" and e["sensor.ad5x_status"][1]["file"] == "benchy.gcode"
    assert e["sensor.ad5x_progress"][0] == "42.3" and e["sensor.ad5x_progress"][1]["unit_of_measurement"] == "%"
    assert e["sensor.ad5x_layer"][0] == "101" and e["sensor.ad5x_layer"][1]["total_layers"] == 240
    assert e["sensor.ad5x_elapsed_time"][0] == "30" and e["sensor.ad5x_time_remaining"][0] == "45"
    assert e["sensor.ad5x_time_remaining"][1]["device_class"] == "duration"
    assert e["sensor.ad5x_end_time"] == ("2027-01-15T08:45:00+00:00", {"friendly_name": "AD5X Estimated end", "device_class": "timestamp", "icon": "mdi:clock-end"})
    assert e["binary_sensor.ad5x_printing"][0] == "on" and e["binary_sensor.ad5x_online"][0] == "on" and e["binary_sensor.ad5x_problem"][0] == "off"
    t = e["sensor.ad5x_nozzle_temperature"]
    assert t[1]["device_class"] == "temperature" and t[1]["unit_of_measurement"] == "°C" and "target" in t[1]
    assert all(v[1]["friendly_name"].startswith("AD5X ") for v in e.values())


def test_idle_offline_and_error_states():
    idle = entities(status(state="ready", progress=100.0, layer=240, remaining_s=None, file="", connected=True))
    assert idle["sensor.ad5x_progress"][0] == "0" and idle["sensor.ad5x_layer"][0] == "0"           # nothing is running
    assert idle["sensor.ad5x_time_remaining"][0] == "unknown" and idle["sensor.ad5x_end_time"][0] == "unknown"
    assert idle["sensor.ad5x_current_file"][0] == "none" and idle["binary_sensor.ad5x_printing"][0] == "off"
    done = entities(status(state="completed", progress=100.0, connected=True))
    assert done["sensor.ad5x_progress"][0] == "100"
    off = entities({"connected": False, "state": "unknown"})
    assert off["sensor.ad5x_status"][0] == "offline" and off["binary_sensor.ad5x_online"][0] == "off"
    assert off["sensor.ad5x_nozzle_temperature"][0] == "unavailable" and off["sensor.ad5x_end_time"][0] == "unavailable"
    assert off["sensor.ad5x_current_file"][0] == "unavailable"
    err = entities(status(state="error", error_code="E007", connected=True))
    assert err["binary_sensor.ad5x_problem"][0] == "on" and err["binary_sensor.ad5x_problem"][1]["error_code"] == "E007"
    paused = entities(status(state="paused", connected=True, remaining_s=None))
    assert paused["binary_sensor.ad5x_printing"][0] == "off" and paused["sensor.ad5x_end_time"][0] == "unknown"


def test_filament_slots_and_the_low_spool_flag():
    e = entities(status(connected=True), spools=Spools(remaining=30), low_g=50)
    assert [k for k in e if k.startswith("sensor.ad5x_slot_")] == [f"sensor.ad5x_slot_{i}" for i in (1, 2, 3, 4)]
    s1, s4 = e["sensor.ad5x_slot_1"], e["sensor.ad5x_slot_4"]
    assert s1[0] == "PLA" and s1[1]["spool"] == "DEEPLEE PLA" and s1[1]["grams_left"] == 30 and s1[1]["low"] is True and s1[1]["color"].startswith("#")
    assert s4[0] == "empty" and s4[1]["has_filament"] is False
    assert e["binary_sensor.ad5x_spool_low"][0] == "on"
    ok = entities(status(connected=True), spools=Spools(remaining=500), low_g=50)
    assert ok["binary_sensor.ad5x_spool_low"][0] == "off" and ok["sensor.ad5x_slot_1"][1]["low"] is False
    never = entities(status(connected=True), spools=Spools(remaining=0), low_g=0)               # a threshold of 0 turns the warning off
    assert never["binary_sensor.ad5x_spool_low"][0] == "off"
    none = entities(status(connected=True, station=None))
    assert not [k for k in none if "slot" in k or "spool_low" in k]                               # printers without a material station


# ---------------------------------------------------------------- talking to Home Assistant


def test_first_publish_sends_everything_then_only_what_changed():
    async def go():
        async with FakeHA() as ha:
            now = [0.0]
            link = HomeAssistant(TOKEN, ha.api, refresh_s=60, clock=lambda: now[0])
            st = status(state="printing", progress=10.0, layer=10, connected=True)
            first = await link.publish(st)
            assert first == len(entities(st)) and len(ha.requests) == first
            assert all(r["auth"] == f"Bearer {TOKEN}" and r["method"] == "POST" for r in ha.requests)
            assert all(r["path"].startswith("/core/api/states/sensor.ad5x_") or r["path"].startswith("/core/api/states/binary_sensor.ad5x_") for r in ha.requests)
            ha.requests.clear()
            assert await link.publish(st) == 0 and ha.requests == []                               # unchanged: nothing is sent
            changed = await link.publish({**st, "progress": 11.0})
            assert changed == 1 and list(ha.states()) == ["sensor.ad5x_progress"]
            assert ha.states()["sensor.ad5x_progress"]["state"] == "11"
            ha.requests.clear()
            now[0] = 61                                                                             # Home Assistant forgets entities on restart
            assert await link.publish({**st, "progress": 11.0}) == len(entities(st))               # so everything is sent again
    asyncio.run(go())


def test_the_token_goes_only_to_the_configured_address_and_never_into_logs(caplog):
    async def go():
        async with FakeHA(status=401) as ha:
            link = HomeAssistant(TOKEN, ha.api)
            with caplog.at_level(logging.DEBUG):
                await link.publish(status(connected=True))
                await link.fire({"event": "finished"})
            return ha
        return None
    ha = asyncio.run(go())
    assert TOKEN not in caplog.text and TOKEN not in repr(Settings(ha_token=TOKEN))
    assert all(r["auth"] == f"Bearer {TOKEN}" for r in ha.requests)


def test_a_refusal_is_reported_once_with_a_hint_and_then_backs_off(caplog):
    async def go():
        async with FakeHA(status=401) as ha:
            now = [0.0]
            link = HomeAssistant(TOKEN, ha.api, clock=lambda: now[0])
            st = status(connected=True)
            with caplog.at_level(logging.INFO, logger="ffdash.hass"):
                assert await link.publish(st) == 0
                tried = len(ha.requests)
                assert tried == 1                                                                   # stopped after the first refusal
                await link.publish({**st, "progress": 5.0}); await link.publish({**st, "progress": 6.0})
                assert len(ha.requests) == tried                                                    # backing off: no hammering
                now[0] = BACKOFF_S + 1
                ha.status = 200
                assert await link.publish(st) > 0                                                   # recovers by itself
            return caplog.text
    text = asyncio.run(go())
    assert text.count("HTTP 401") == 1 and "Home Assistant API access" in text and "updating again" in text


def test_an_unreachable_home_assistant_never_raises_or_spams(caplog):
    async def go():
        link = HomeAssistant(TOKEN, "http://127.0.0.1:9/core/api", clock=lambda: 0.0)
        with caplog.at_level(logging.INFO, logger="ffdash.hass"):
            assert await link.publish(status(connected=True)) == 0
            assert await link.fire({"event": "finished"}) is False
            await link.shutdown()
    asyncio.run(go())
    assert caplog.text.count("Could not reach Home Assistant") <= 2 and TOKEN not in caplog.text


def test_events_are_fired_with_the_alert_as_data():
    async def go():
        async with FakeHA() as ha:
            link = HomeAssistant(TOKEN, ha.api)
            ev = {"event": "finished", "file": "a.gcode", "progress": 100}
            assert await link.fire(ev) is True
            for bad in ("", "Finished", "../states/x", "a b", "x" * 80, "9lives", "finished/../x"):
                assert await link.fire({"event": bad}) is False                                     # only plain names reach the URL
            assert await HomeAssistant("").fire(ev) is False                                         # disabled without a token
            return ha.events()
    assert asyncio.run(go()) == [("ad5x_monitor_finished", {"event": "finished", "file": "a.gcode", "progress": 100})]


def test_job_alerts_also_reach_home_assistant_as_events():
    async def go():
        async with FakeHA() as ha:
            link = HomeAssistant(TOKEN, ha.api)
            tracker = JobTracker(Notifier(""), DataStore(None), ha=link)
            for state, progress in (("ready", 0), ("printing", 5), ("printing", 50), ("paused", 50), ("printing", 60), ("completed", 100)):
                tracker.process(status(state=state, progress=progress, file="a.gcode", connected=True, updated_at=1_800_000_000))
                await asyncio.sleep(0)
            await asyncio.sleep(0.3)
            return [name for name, _ in ha.events()]
    names = asyncio.run(go())
    assert names[:2] == ["ad5x_monitor_started", "ad5x_monitor_paused"] and "ad5x_monitor_finished" in names


def test_the_backend_publishes_while_running_and_marks_everything_unavailable_when_it_stops():
    async def go():
        async with FakeHA() as ha:
            b = MockBackend(Settings(mock=True, poll_seconds=2, ha_token=TOKEN, ha_api=ha.api))
            await b.start()
            for _ in range(100):
                if "sensor.ad5x_status" in ha.states():
                    break
                await asyncio.sleep(0.05)
            running = dict(ha.states())
            await b.stop()
            return running, ha.states()
    running, after = asyncio.run(go())
    assert running["sensor.ad5x_status"]["state"] in ("ready", "printing") and "sensor.ad5x_slot_1" in running
    assert after["sensor.ad5x_status"]["state"] == "offline" and after["binary_sensor.ad5x_online"]["state"] == "off"
    assert after["sensor.ad5x_progress"]["state"] == "unavailable"


def test_without_a_token_nothing_is_sent_and_nothing_breaks():
    async def go():
        link = HomeAssistant("")
        assert link.enabled is False and await link.publish(status(connected=True)) == 0
        link.schedule(status(connected=True))
        await link.shutdown()
        b = MockBackend(Settings(mock=True, poll_seconds=2))
        await b.start(); await asyncio.sleep(0.2); await b.stop()
    asyncio.run(go())


# ---------------------------------------------------------------- configuration


def test_settings_validate_the_api_address_only_when_it_is_used():
    ok = Settings(mock=True, ha_token="t", ha_api="http://supervisor/core/api")
    ok.validate()
    for bad in ("ftp://x/api", "http://user:pw@host/api", "not a url", "http:///api", "http://a b/api"):
        with pytest.raises(ConfigError):
            Settings(mock=True, ha_token="t", ha_api=bad).validate()
    Settings(mock=True, ha_token="", ha_api="ftp://ignored").validate()
    assert Settings.from_env({"FF_MOCK": "1", "FF_HA_TOKEN": " tok ", "FF_HA_API": "http://h:8123/api"}).ha_token == "tok"


def test_the_add_on_passes_the_supervisor_token_only_when_the_option_is_on(monkeypatch):
    sys.path.insert(0, str(ROOT / "ad5x_monitor"))
    import importlib
    run = importlib.import_module("run")
    monkeypatch.setenv("SUPERVISOR_TOKEN", TOKEN)
    base = {"check_code": "12345678"}
    assert run.env_from_options({**base, "ha_entities": True})["FF_HA_TOKEN"] == TOKEN
    assert run.env_from_options(base)["FF_HA_TOKEN"] == TOKEN                                       # on by default
    assert run.env_from_options({**base, "ha_entities": False})["FF_HA_TOKEN"] == ""
    monkeypatch.delenv("SUPERVISOR_TOKEN")
    assert run.env_from_options({**base, "ha_entities": True})["FF_HA_TOKEN"] == ""                   # outside Home Assistant


def test_manifest_asks_for_api_access_and_documents_the_option():
    cfg = yaml.safe_load((ROOT / "ad5x_monitor/config.yaml").read_text())
    assert cfg["homeassistant_api"] is True and cfg["options"]["ha_entities"] is True and cfg["schema"]["ha_entities"] == "bool"
    assert set(cfg["options"]) == set(cfg["schema"])
    tr = yaml.safe_load((ROOT / "ad5x_monitor/translations/en.yaml").read_text())
    assert "ha_entities" in tr["configuration"] and set(tr["configuration"]) == set(cfg["options"])
    docs = (ROOT / "ad5x_monitor/DOCS.md").read_text()
    for needle in ("sensor.ad5x_status", "ad5x_monitor_finished", "unique ID", "Nothing can be controlled"):
        assert needle in docs, needle
