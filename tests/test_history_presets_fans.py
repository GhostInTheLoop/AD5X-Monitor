import asyncio
import inspect
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ffdash.backend import MockBackend, RealBackend
from ffdash.config import Settings
from ffdash.events import JobEvents, Notifier
from ffdash.jobs import JobTracker
from ffdash.server import create_app
from ffdash.store import DataStore

H = {"X-FF-Request": "1"}


def client(tmp_path=None, **kw):
    s = Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path) if tmp_path else "", **kw)
    b = MockBackend(s)
    return TestClient(create_app(s, b), base_url="http://localhost"), b


# ---------------------------------------------------------------- fans keep the other live values


def test_fan_changes_keep_z_offset_speed_and_the_other_fan():
    from ffdash.backend import RealBackend as RB

    sent = []

    class Control:
        async def _send_printer_control_cmd(self, z_offset=0.0, print_speed=100, chamber_fan_speed=100, cooling_fan_speed=100):
            sent.append((z_offset, print_speed, chamber_fan_speed, cooling_fan_speed))
            return True

    class Client:
        control = Control()

    rb = RB(Settings(check_code="12345678", printer_host="10.0.0.1", serial="SNX"))
    rb._status = {"z_offset": 0.06, "speed_adjust": 115, "fans": {"cooling": 70, "chamber": 20}}
    rb._client = Client()
    asyncio.run(rb.set_fan("cooling", 40))
    asyncio.run(rb.set_fan("chamber", 0))      # straight after, before any poll
    assert sent == [(0.06, 115, 20, 40), (0.06, 115, 0, 40)]


# ---------------------------------------------------------------- fans API


def test_fan_endpoint_validation_and_state_rules():
    c, b = client()
    with c:
        assert c.post("/api/fan", json={"fan": "cooling", "percent": 55}, headers=H).status_code == 200
        assert ("fan", "cooling", 55) in b.calls and c.get("/api/status").json()["fans"]["cooling"] == 55
        for body in ({"fan": "cooling", "percent": 101}, {"fan": "cooling", "percent": -1}, {"fan": "exhaust", "percent": 5}, {"fan": "cooling"}):
            assert c.post("/api/fan", json=body, headers=H).status_code == 422, body
        b.state = "ready"
        assert c.post("/api/fan", json={"fan": "chamber", "percent": 50}, headers=H).status_code == 409
        assert c.post("/api/speed", json={"percent": 100}, headers=H).status_code == 409   # speed is print-only too
    ro, rb = client(read_only=True)
    with ro:
        assert ro.post("/api/fan", json={"fan": "cooling", "percent": 50}, headers=H).status_code == 403 and rb.calls == []


# ---------------------------------------------------------------- presets


def test_presets_listed_clamped_and_idle_only():
    c, b = client(max_nozzle=230, max_bed=70)
    with c:
        presets = c.get("/api/config").json()["presets"]
        assert presets["PLA"] == {"nozzle": 210, "bed": 60}
        assert presets["PETG"] == {"nozzle": 230, "bed": 70} and presets["ABS"] == {"nozzle": 230, "bed": 70}  # clamped to the caps
        assert c.post("/api/preheat", json={"preset": "PLA"}, headers=H).status_code == 409     # mock starts mid-print
        assert c.post("/api/cooldown", headers=H).status_code == 409
        b.state = "ready"
        assert c.post("/api/preheat", json={"preset": "PETG"}, headers=H).status_code == 200
        assert [x for x in b.calls if x[0] == "temp"] == [("temp", "nozzle", 230), ("temp", "bed", 70)]
        assert c.post("/api/preheat", json={"preset": "NOPE"}, headers=H).status_code == 422
        assert c.post("/api/cooldown", headers=H).status_code == 200
        assert [x for x in b.calls if x[0] == "temp"][-2:] == [("temp", "nozzle", 0), ("temp", "bed", 0)]
    ro, rb = client(read_only=True)
    with ro:
        rb.state = "ready"
        assert ro.post("/api/preheat", json={"preset": "PLA"}, headers=H).status_code == 403 and rb.calls == []


# ---------------------------------------------------------------- store


def test_store_persists_history_and_prints_and_survives_corruption(tmp_path):
    now = time.time()
    s = DataStore(tmp_path)
    s.save_history([{"t": now - 7200, "nozzle": 1}, {"t": now - 60, "nozzle": 2}, {"t": "bad"}, "junk"])
    assert [x["nozzle"] for x in DataStore(tmp_path).load_history()] == [2]                  # old and malformed samples dropped
    for i in range(3):
        s.add_print({"file": f"p{i}.gcode", "result": "finished", "duration_s": 3600, "filament_g": 10.0})
    s.add_print({"file": "x", "result": "failed", "duration_s": 1800, "filament_g": 5})
    with open(tmp_path / "prints.jsonl", "a") as fh:
        fh.write("{torn line\n")
    p = DataStore(tmp_path).prints()
    assert [r["file"] for r in p["items"]][:2] == ["x", "p2.gcode"] and p["totals"] == {"count": 4, "finished": 3, "hours": 3.5, "filament_g": 35.0, "cost": 0.0}
    assert oct((tmp_path / "prints.jsonl").stat().st_mode & 0o777) == "0o600" and oct((tmp_path / "history.json").stat().st_mode & 0o777) == "0o600"
    DataStore(tmp_path).clear_prints()
    assert DataStore(tmp_path).prints()["items"] == []
    (tmp_path / "history.json").write_text("not json")
    assert DataStore(tmp_path).load_history() == []


def test_store_trims_and_works_without_a_directory(tmp_path):
    s = DataStore(tmp_path, max_prints=5)
    for i in range(120):
        s.add_print({"file": f"f{i}", "result": "finished", "duration_s": 1})
    assert len(s._read_prints()) <= 105 and s.prints()["items"][0]["file"] == "f119"
    m = DataStore(None)
    m.add_print({"file": "a", "result": "failed"})
    assert m.prints()["items"][0]["file"] == "a" and m.load_history() == []
    m.save_history([{"t": time.time()}])        # no directory: silently nothing


# ---------------------------------------------------------------- job log


def st(state, **kw):
    return {"state": state, "file": "part.gcode", "name": "Shop", "progress": 50.0, "layer": 5, "total_layers": 10,
            "elapsed_s": 600, "error_code": "", "filament": {"weight_g": 8.5}, **kw}


def test_tracker_records_finished_cancelled_and_failed_prints_with_last_known_numbers(tmp_path):
    store = DataStore(tmp_path)
    t = JobTracker(Notifier(""), store)
    t.process(st("ready", progress=0, elapsed_s=0))
    t.process(st("printing")); t.process(st("printing", progress=96.0, elapsed_s=3500, filament={"weight_g": 20.0}))
    t.process(st("completed", progress=0, elapsed_s=0, filament={"weight_g": 0}))                # printer zeroes everything at the end
    t.process(st("ready", progress=0, elapsed_s=0))
    t.process(st("printing", elapsed_s=120)); t.process(st("cancelled", progress=0, elapsed_s=0))
    t.process(st("printing", elapsed_s=30)); t.process(st("error", error_code="E0011", elapsed_s=0))
    items = store.prints()["items"]
    assert [(r["result"], r["duration_s"]) for r in items] == [("failed", 30), ("cancelled", 120), ("finished", 3500)]
    assert items[0]["error_code"] == "E0011" and items[2]["filament_g"] == 20.0 and items[2]["progress"] == 96.0
    assert items[2]["started"] == items[2]["ended"] - 3500


def test_history_survives_a_restart_and_prints_api(tmp_path):
    async def run_once():
        s = Settings(mock=True, poll_seconds=0.05, data_dir=str(tmp_path))
        b = MockBackend(s)
        await b.start(); await asyncio.sleep(0.4); await b.cancel(); await asyncio.sleep(0.3)   # ends the mock print
        await b.stop()
        return b

    first = asyncio.run(run_once())
    assert (tmp_path / "history.json").exists() and len(first.history()) >= 5
    second = MockBackend(Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path)))
    assert len(second.history()) >= len(first.history())                                          # chart restored after restart
    c = TestClient(create_app(Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path)), second), base_url="http://localhost")
    with c:
        body = c.get("/api/prints").json()
        assert body["items"][0]["result"] == "cancelled" and body["items"][0]["file"] == "benchy_4color.gcode"
        assert body["totals"]["count"] == 1
        assert c.get("/api/prints?limit=0").status_code == 422
        assert c.delete("/api/prints").status_code == 403                                         # CSRF header
        assert c.delete("/api/prints", headers=H).status_code == 200 and c.get("/api/prints").json()["items"] == []
    ro = TestClient(create_app(Settings(mock=True, poll_seconds=60, read_only=True), MockBackend(Settings(mock=True))), base_url="http://localhost")
    with ro:
        assert ro.delete("/api/prints", headers=H).status_code == 403
