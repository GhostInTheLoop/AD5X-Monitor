"""Maintenance reminders counted in print hours."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.hass import entities  # noqa: E402
from ffdash.events import Notifier  # noqa: E402
from ffdash.jobs import JobTracker  # noqa: E402
from ffdash.maintenance import DEFAULT_TASKS, MAX_TASKS, MaintenanceError, MaintenanceStore  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.store import DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
H = {"X-FF-Request": "1"}
HOUR = 3600


def store(tmp_path=None):
    return MaintenanceStore(DataStore(tmp_path))


def row(m, name_part):
    return next(t for t in m.view()["tasks"] if name_part in t["name"])


# ---------------------------------------------------------------- the store


def test_starts_with_sensible_jobs_and_no_hours():
    m = store()
    v = m.view()
    assert v["total_h"] == 0 and v["due"] == 0 and [t["name"] for t in v["tasks"]] == [n for n, _ in DEFAULT_TASKS]
    assert all(t["state"] == "ok" and t["left_h"] == t["every_h"] for t in v["tasks"])


def test_hours_accumulate_and_jobs_move_from_ok_to_soon_to_overdue():
    m = store()
    t = m.create("Replace the hotend", 100)
    tid = t["id"]
    assert row(m, "Replace the hotend")["state"] == "ok"
    m.add_seconds(80 * HOUR)
    assert row(m, "Replace the hotend") == {**row(m, "Replace the hotend"), "left_h": 20.0, "state": "ok"}
    m.add_seconds(15 * HOUR)                                                              # 5 h left: soon
    assert row(m, "Replace the hotend")["state"] == "soon" and m.due_count() == 0
    m.add_seconds(5 * HOUR)                                                               # 0 left: due
    r = row(m, "Replace the hotend")
    assert r["state"] == "overdue" and r["left_h"] == 0 and m.due_count() == 1
    m.add_seconds(2.5 * HOUR)
    assert row(m, "Replace the hotend")["left_h"] == -2.5 and m.view()["total_h"] == 102.5
    m.done(tid)
    assert row(m, "Replace the hotend")["state"] == "ok" and row(m, "Replace the hotend")["left_h"] == 100.0


def test_a_job_is_reported_once_when_it_becomes_due_until_it_is_marked_done():
    m = store()
    m.tasks.clear()
    a = m.create("A", 10)
    m.create("B", 20)
    assert m.add_seconds(9 * HOUR) == []
    newly = m.add_seconds(1 * HOUR)
    assert [n["name"] for n in newly] == ["A"] and newly[0]["print_hours"] == 10.0
    assert m.add_seconds(1 * HOUR) == []                                                   # already told you
    assert [n["name"] for n in m.add_seconds(9 * HOUR)] == ["B"]
    m.done(a["id"])
    assert [n["name"] for n in m.add_seconds(10 * HOUR)] == ["A"]                         # due again after being marked done


def test_bad_durations_are_ignored():
    m = store()
    for bad in (0, -5, float("nan"), None, "3600", True, [1], {"a": 1}):
        assert m.add_seconds(bad) == []
    assert m.total_s == 0                                                                   # the exact total, not the rounded view
    m.add_seconds(10 ** 12)                                                                # absurd values are capped, not stored as-is
    assert m.view()["total_h"] == 100000.0


def test_correcting_the_total_recomputes_what_is_due():
    m = store()
    m.tasks.clear()
    a = m.create("A", 100)
    m.set_hours(150)                                                                        # the printer already has 150 h
    assert row(m, "A")["state"] == "overdue" and row(m, "A")["left_h"] == -50.0
    assert m.add_seconds(60) == []                                                          # no surprise alert for a state you set yourself
    m.done(a["id"])
    m.set_hours(10)
    assert row(m, "A")["state"] == "ok" and row(m, "A")["done_h"] == 150.0 and row(m, "A")["left_h"] == 240.0


def test_validation_of_names_hours_and_ids():
    m = store()
    for bad in ("", "   ", "x" * 61, "a\nb", "a\x00b", None, 5, ["a"]):
        with pytest.raises(MaintenanceError):
            m.create(bad, 100)
    for bad in (0, 0.5, -1, 100001, True, "100", None, float("nan"), float("inf"), [1]):
        with pytest.raises(MaintenanceError):
            m.create("ok", bad)
    for bad in (-1, 100001, True, "5", None, float("nan")):
        with pytest.raises(MaintenanceError):
            m.set_hours(bad)
    t = m.create("x", 10)
    with pytest.raises(MaintenanceError) as e:
        m.update(t["id"], {"nope": 1})
    assert e.value.status == 422
    for tid in ("nope", "../../etc", "", "ZZZZZZZZ"):
        for fn in (m.done, m.delete):
            with pytest.raises(MaintenanceError) as e:
                fn(tid)
            assert e.value.status == 404
    while len(m.tasks) < MAX_TASKS:
        m.create("fill", 5)
    with pytest.raises(MaintenanceError) as e:
        m.create("one more", 5)
    assert e.value.status == 409


def test_everything_is_saved_and_reloaded(tmp_path):
    m = store(tmp_path)
    t = m.create("Grease the rods", 120)
    m.add_seconds(30 * HOUR)
    m.done(row(m, "extruder")["id"])
    again = store(tmp_path)
    assert again.view() == m.view() and any(x["name"] == "Grease the rods" for x in again.view()["tasks"])
    assert oct((tmp_path / "maintenance.json").stat().st_mode & 0o777) == "0o600"


def test_a_damaged_file_never_breaks_start_up(tmp_path):
    (tmp_path / "maintenance.json").write_text("{not json")
    assert [t["name"] for t in store(tmp_path).view()["tasks"]] == [n for n, _ in DEFAULT_TASKS]
    (tmp_path / "maintenance.json").write_text(json.dumps({"total_s": "lots", "tasks": "nope"}))
    assert len(store(tmp_path).view()["tasks"]) == len(DEFAULT_TASKS)
    (tmp_path / "maintenance.json").write_text(json.dumps({"total_s": 7200, "tasks": [
        {"id": "aaaaaaaa", "name": "good", "every_h": 10, "done_h": 0}, {"id": "../x", "name": "bad id", "every_h": 10},
        {"id": "bbbbbbbb", "name": "", "every_h": 10}, {"id": "cccccccc", "name": "bad hours", "every_h": 0}]}))
    v = store(tmp_path).view()
    assert [t["name"] for t in v["tasks"]] == ["good"] and v["total_h"] == 2.0                # bad records are skipped, the rest is kept


# ---------------------------------------------------------------- print hours come from ended prints


def feed(tracker, state_seq, file="a.gcode", elapsed=3600):
    base = {"connected": True, "file": file, "updated_at": 1_800_000_000, "name": "AD5X"}
    for state in state_seq:
        tracker.process({**base, "state": state, "progress": 50, "elapsed_s": elapsed})


class Sink:
    enabled = True

    def __init__(self):
        self.events = []

    async def send(self, ev):
        self.events.append(ev)
        return True


def test_ended_prints_add_their_time_and_announce_a_job_that_became_due():
    async def go():
        m = store()
        m.tasks.clear()
        m.create("Check the nozzle", 3)
        sink = Sink()
        tracker = JobTracker(sink, DataStore(None), maintenance=m)
        for end, secs in (("completed", 2 * HOUR), ("cancelled", 1 * HOUR), ("error", 5 * HOUR)):
            feed(tracker, ["ready", "printing", end], elapsed=secs)
            await asyncio.sleep(0.05)
        return m, sink.events
    m, events = asyncio.run(go())
    assert m.view()["total_h"] >= 3.0
    due = [e for e in events if e["event"] == "maintenance_due"]
    assert len(due) == 1 and due[0]["task"] == "Check the nozzle" and due[0]["every_h"] == 3 and due[0]["print_hours"] >= 3.0
    assert [e["event"] for e in events].index("maintenance_due") > [e["event"] for e in events].index("finished")     # after the print's own alert


def test_a_print_without_a_duration_adds_nothing():
    m = store()
    tracker = JobTracker(Notifier(""), DataStore(None), maintenance=m)
    feed(tracker, ["ready", "printing", "completed"], elapsed=0)
    assert m.view()["total_h"] == 0


# ---------------------------------------------------------------- the web API


def client(read_only=False):
    s = Settings(mock=True, poll_seconds=60, read_only=read_only)
    b = MockBackend(s)
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_api_lists_creates_edits_completes_and_deletes():
    c, b = client()
    with c:
        v = c.get("/api/maintenance").json()
        assert v["total_h"] == 0 and len(v["tasks"]) == len(DEFAULT_TASKS)
        t = c.post("/api/maintenance/tasks", json={"name": "Check the fans", "every_h": 80}, headers=H).json()
        assert t["name"] == "Check the fans" and t["left_h"] == 80.0
        e = c.put(f"/api/maintenance/tasks/{t['id']}", json={"every_h": 40}, headers=H).json()
        assert e["every_h"] == 40.0 and e["name"] == "Check the fans"
        assert c.put("/api/maintenance/hours", json={"hours": 45}, headers=H).json()["total_h"] == 45.0
        assert next(x for x in c.get("/api/maintenance").json()["tasks"] if x["id"] == t["id"])["state"] == "overdue"
        d = c.post(f"/api/maintenance/tasks/{t['id']}/done", headers=H).json()
        assert d["state"] == "ok" and d["done_h"] == 45.0
        assert c.delete(f"/api/maintenance/tasks/{t['id']}", headers=H).status_code == 200
        assert all(x["id"] != t["id"] for x in c.get("/api/maintenance").json()["tasks"])


def test_api_guards_csrf_read_only_validation_and_unknown_ids():
    c, b = client()
    with c:
        t = c.post("/api/maintenance/tasks", json={"name": "x", "every_h": 10}, headers=H).json()
        for method, path, body in (("post", "/api/maintenance/tasks", {"name": "y", "every_h": 5}), ("put", f"/api/maintenance/tasks/{t['id']}", {"every_h": 5}),
                                   ("post", f"/api/maintenance/tasks/{t['id']}/done", None), ("delete", f"/api/maintenance/tasks/{t['id']}", None),
                                   ("put", "/api/maintenance/hours", {"hours": 5})):
            assert getattr(c, method)(path, **({"json": body} if body is not None else {})).status_code == 403, path          # CSRF header required
        for body in ({}, {"name": ""}, {"name": "a\nb", "every_h": 5}, {"name": "ok", "every_h": 0}, {"name": "ok", "every_h": 1e9}, {"name": "ok"}):
            assert c.post("/api/maintenance/tasks", json=body, headers=H).status_code == 422, body
        assert c.put("/api/maintenance/hours", json={"hours": -1}, headers=H).status_code == 422
        assert c.put("/api/maintenance/hours", json={}, headers=H).status_code == 422
        assert c.put(f"/api/maintenance/tasks/{t['id']}", json={"every_h": 0}, headers=H).status_code == 422
        for path in ("/api/maintenance/tasks/zzzzzzzz/done",):
            assert c.post(path, headers=H).status_code == 404
        assert c.delete("/api/maintenance/tasks/zzzzzzzz", headers=H).status_code == 404
        assert c.put("/api/maintenance/tasks/zzzzzzzz", json={"every_h": 5}, headers=H).status_code == 404
    ro, rb = client(read_only=True)
    with ro:
        assert ro.get("/api/maintenance").status_code == 200                                # reading is allowed
        assert ro.post("/api/maintenance/tasks", json={"name": "y", "every_h": 5}, headers=H).status_code == 403
        assert ro.put("/api/maintenance/hours", json={"hours": 5}, headers=H).status_code == 403
        assert ro.post("/api/maintenance/tasks/aaaaaaaa/done", headers=H).status_code == 403


# ---------------------------------------------------------------- Home Assistant and the page


def test_home_assistant_gets_print_hours_and_a_maintenance_due_flag():
    m = store()
    m.tasks.clear()
    m.create("Check the nozzle", 5)
    st = MockBackend(Settings(mock=True)).status()
    e = entities(st, maintenance=m)
    assert e["sensor.ad5x_print_hours"][0] == "0" and e["binary_sensor.ad5x_maintenance_due"] == ("off", e["binary_sensor.ad5x_maintenance_due"][1])
    m.add_seconds(6 * HOUR)
    e = entities(st, maintenance=m)
    assert e["sensor.ad5x_print_hours"][0] == "6" and e["binary_sensor.ad5x_maintenance_due"][0] == "on"
    assert e["binary_sensor.ad5x_maintenance_due"][1]["jobs"] == ["Check the nozzle"]
    assert "sensor.ad5x_print_hours" not in entities(st)                                    # not published when there is no store


def test_the_page_has_the_maintenance_card():
    html = (ROOT / "ad5x_monitor/ffdash/static/index.html").read_text(encoding="utf-8")
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    for needle in ('id="card-maint"', 'id="maint-list"', 'id="maint-add"', 'id="maint-hours"', "control-only"):
        assert needle in html, needle
    for needle in ("loadMaintenance", "api/maintenance/tasks", "/done", "api/maintenance/hours", "overdue by", "due in", "loadMaintenance(), loadQueue()]"):
        assert needle in js, needle
