"""The print queue: files waiting their turn. Nothing starts by itself."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.queue import MAX_ITEMS, QueueError, QueueStore  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.store import DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
APP_JS = ROOT / "ad5x_monitor" / "ffdash" / "static" / "app.js"
H = {"X-FF-Request": "1"}


def names(q):
    return [i["file"] for i in q.view()["items"]]


# ---------------------------------------------------------------- the store


def test_entries_keep_their_order_and_can_be_moved_and_removed():
    q = QueueStore(DataStore(None))
    a, b, c = (q.add(n) for n in ("a.gcode", "b.gcode", "c.gcode"))
    assert names(q) == ["a.gcode", "b.gcode", "c.gcode"] and q.first()["file"] == "a.gcode"
    q.move(c["id"], "up")
    assert names(q) == ["a.gcode", "c.gcode", "b.gcode"]
    q.move(a["id"], "up")                                                         # already first: nothing happens, no error
    q.move(b["id"], "down")                                                       # already last
    assert names(q) == ["a.gcode", "c.gcode", "b.gcode"]
    q.move(a["id"], "down")
    assert names(q) == ["c.gcode", "a.gcode", "b.gcode"]
    q.remove(a["id"])
    assert names(q) == ["c.gcode", "b.gcode"]
    q.clear()
    assert q.view()["items"] == [] and q.first() is None


def test_the_same_file_can_be_queued_twice_and_each_entry_is_its_own():
    q = QueueStore(DataStore(None))
    a, b = q.add("cube.gcode"), q.add("cube.gcode")
    assert a["id"] != b["id"]
    q.remove(a["id"])
    assert [i["id"] for i in q.view()["items"]] == [b["id"]]


def test_entries_are_validated():
    q = QueueStore(DataStore(None))
    for bad in ("", " x", "x ", "a/b.gcode", "a\\b.gcode", "a\nb.gcode", "a\x00b", ".", "..", "x" * 256, None, 5, ["a"], True):
        with pytest.raises(QueueError):
            q.add(bad)
    for bad in ({"0": 5}, {"0": 0}, {"4": 1}, {"-1": 1}, {"x": 1}, {"0": "1"}, {"0": True}, {"0": 1.5}, {0: 1, 1: 2, 2: 3, 3: 4, 4: 1}, [1], "x", {"00": 1}, {"1.0": 1}):
        with pytest.raises(QueueError):
            q.add("a.gcode", True, bad)
    assert q.view()["items"] == []
    item = q.add("a.gcode", "yes", {0: 2, "1": 3})                                 # a non-boolean levelling value means the default (on)
    assert item["leveling"] is True and item["mapping"] == {"0": 2, "1": 3}
    for odd in (0, "", [], "no", 1):
        assert q.add("odd.gcode", odd)["leveling"] is True                          # only a real true/false is taken; anything else means the default
    assert q.add("b.gcode", False)["leveling"] is False and q.add("c.gcode", None, None)["mapping"] == {}


def test_the_queue_is_limited():
    q = QueueStore(DataStore(None))
    for i in range(MAX_ITEMS):
        q.add(f"f{i}.gcode")
    with pytest.raises(QueueError) as e:
        q.add("one-too-many.gcode")
    assert e.value.status == 409 and len(q.view()["items"]) == MAX_ITEMS


def test_unknown_entries_cannot_be_moved_or_removed():
    q = QueueStore(DataStore(None))
    q.add("a.gcode")
    for bad in ("deadbeef", "", None, 5, "../x"):
        with pytest.raises(QueueError) as e:
            q.remove(bad)
        assert e.value.status == 404
        with pytest.raises(QueueError):
            q.move(bad, "up")
    with pytest.raises(QueueError) as e:
        q.move(q.first()["id"], "sideways")
    assert e.value.status == 422
    assert names(q) == ["a.gcode"]


def test_the_queue_survives_a_restart_and_tolerates_a_damaged_file(tmp_path):
    ds = DataStore(tmp_path)
    q = QueueStore(ds)
    q.add("a.gcode", False, {"0": 2})
    b = q.add("b.gcode")
    q.move(b["id"], "up")
    again = QueueStore(DataStore(tmp_path))
    assert names(again) == ["b.gcode", "a.gcode"] and again.view()["items"][1]["mapping"] == {"0": 2} and again.view()["items"][1]["leveling"] is False
    assert (tmp_path / "queue.json").stat().st_mode & 0o777 == 0o600
    (tmp_path / "queue.json").write_text("{not json")
    assert QueueStore(DataStore(tmp_path)).view()["items"] == []
    (tmp_path / "queue.json").write_text(json.dumps({"items": [{"id": "abcdef01", "file": "ok.gcode"}, {"id": "zz", "file": "bad-id.gcode"},
                                                                 {"id": "abcdef02", "file": "../evil"}, "junk", {"id": "abcdef03", "file": "m.gcode", "mapping": {"0": 99}},
                                                                 {"id": "abcdef04", "file": "fine.gcode", "mapping": {"0": 3}, "leveling": False}]}))
    assert names(QueueStore(DataStore(tmp_path))) == ["ok.gcode", "fine.gcode"]       # damaged entries are dropped, good ones kept
    (tmp_path / "queue.json").write_text(json.dumps({"items": [{"id": "%08x" % i, "file": f"f{i}.gcode"} for i in range(MAX_ITEMS + 5)]}))
    assert len(QueueStore(DataStore(tmp_path)).view()["items"]) == MAX_ITEMS               # a file with too many entries is cut to the limit
    (tmp_path / "queue.json").write_text(json.dumps({"items": "no"}))
    assert QueueStore(DataStore(tmp_path)).view()["items"] == []


# ---------------------------------------------------------------- the API


def client(read_only=False, state="ready"):
    s = Settings(mock=True, poll_seconds=60, read_only=read_only)
    b = MockBackend(s)
    b.state = state
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_adding_listing_moving_and_removing_through_the_api():
    c, b = client()
    with c:
        assert c.get("/api/queue").json() == {"items": [], "max": MAX_ITEMS}
        a = c.post("/api/queue", json={"file": "calibration_cube.gcode", "leveling": False}, headers=H).json()
        m = c.post("/api/queue", json={"file": "benchy_4color.gcode", "mapping": {"0": 2, "1": 1}}, headers=H).json()
        assert a["leveling"] is False and m["mapping"] == {"0": 2, "1": 1}
        assert [i["file"] for i in c.get("/api/queue").json()["items"]] == ["calibration_cube.gcode", "benchy_4color.gcode"]
        v = c.post(f"/api/queue/{m['id']}/move", json={"direction": "up"}, headers=H).json()
        assert [i["file"] for i in v["items"]] == ["benchy_4color.gcode", "calibration_cube.gcode"]
        assert c.post(f"/api/queue/{m['id']}/move", json={"direction": "left"}, headers=H).status_code == 422
        assert c.post("/api/queue/deadbeef/move", json={"direction": "up"}, headers=H).status_code == 404
        v = c.delete(f"/api/queue/{a['id']}", headers=H).json()
        assert [i["file"] for i in v["items"]] == ["benchy_4color.gcode"]
        assert c.delete(f"/api/queue/{a['id']}", headers=H).status_code == 404
        assert b.calls == [] or all(call[0] != "print" for call in b.calls)           # queueing never touches the printer


def test_only_files_on_the_printer_with_valid_slots_can_be_queued():
    c, _ = client()
    with c:
        assert c.post("/api/queue", json={"file": "not-on-the-printer.gcode"}, headers=H).status_code == 404
        assert c.post("/api/queue", json={"file": "benchy_4color.gcode", "mapping": {"9": 1}}, headers=H).status_code == 422
        assert c.post("/api/queue", json={"file": "benchy_4color.gcode", "mapping": {"0": 7}}, headers=H).status_code == 422
        assert c.post("/api/queue", json={"file": ""}, headers=H).status_code == 422
        assert c.get("/api/queue").json()["items"] == []
        ok = c.post("/api/queue", json={"file": "benchy_4color.gcode"}, headers=H)                  # the printer may be busy: queueing is still fine
    busy, _ = client(state="printing")
    with busy:
        assert ok.status_code == 200
        assert busy.post("/api/queue", json={"file": "calibration_cube.gcode"}, headers=H).status_code == 200


def test_start_next_prints_the_first_entry_with_its_slots_and_removes_only_it():
    c, b = client()
    with c:
        c.post("/api/queue", json={"file": "benchy_4color.gcode", "leveling": False, "mapping": {"0": 2, "1": 1}}, headers=H)
        c.post("/api/queue", json={"file": "calibration_cube.gcode"}, headers=H)
        r = c.post("/api/queue/start", json={"confirm": True}, headers=H)
        assert r.status_code == 200 and r.json()["started"] == "benchy_4color.gcode"
        assert ("print", "benchy_4color.gcode", False, {0: 2, 1: 1}) in b.calls
        assert {(t["tool"], t["slot"]) for t in b.spools.plan["tools"]} == {(0, 2), (1, 1)}           # the spools are charged as for any print
        assert [i["file"] for i in c.get("/api/queue").json()["items"]] == ["calibration_cube.gcode"]


def test_start_next_needs_confirmation_and_a_free_printer_and_leaves_the_queue_alone_when_refused():
    c, b = client()
    with c:
        assert c.post("/api/queue/start", json={"confirm": True}, headers=H).status_code == 404        # nothing queued
        c.post("/api/queue", json={"file": "calibration_cube.gcode"}, headers=H)
        assert c.post("/api/queue/start", json={}, headers=H).status_code == 400
        assert c.post("/api/queue/start", json={"confirm": "yes"}, headers=H).status_code == 400
        assert c.post("/api/queue/start", headers=H).status_code == 400
        b.state = "printing"
        assert c.post("/api/queue/start", json={"confirm": True}, headers=H).status_code == 409        # busy
        b.state = "ready"
        b._files = [f for f in b._files if f["name"] != "calibration_cube.gcode"]                      # the file was deleted meanwhile
        assert c.post("/api/queue/start", json={"confirm": True}, headers=H).status_code == 404
        assert [i["file"] for i in c.get("/api/queue").json()["items"]] == ["calibration_cube.gcode"]   # still waiting, to be removed or retried
        assert not [call for call in b.calls if call[0] == "print"]


def test_a_refusal_by_the_printer_keeps_the_entry():
    c, b = client()
    with c:
        c.post("/api/queue", json={"file": "benchy_4color.gcode", "mapping": {"0": 1, "1": 1}}, headers=H)
        b.slots[0]["has_filament"] = False                                                              # slot 1 is empty: the mock refuses
        r = c.post("/api/queue/start", json={"confirm": True}, headers=H)
        assert r.status_code == 409 and "loaded slot" in r.json()["detail"]
        assert len(c.get("/api/queue").json()["items"]) == 1 and b.spools.plan is None


def test_the_queue_needs_the_request_header_and_is_refused_in_read_only_mode():
    c, b = client()
    with c:
        c.post("/api/queue", json={"file": "calibration_cube.gcode"}, headers=H)
        qid = c.get("/api/queue").json()["items"][0]["id"]
        for method, path, body in (("post", "/api/queue", {"file": "calibration_cube.gcode"}), ("post", "/api/queue/start", {"confirm": True}),
                                   ("post", f"/api/queue/{qid}/move", {"direction": "down"}), ("delete", f"/api/queue/{qid}", None)):
            r = getattr(c, method)(path, **({"json": body} if body is not None else {}))
            assert r.status_code == 403, (path, r.status_code)                                          # no CSRF header
    ro, rb = client(read_only=True)
    with ro:
        rb.queue.add("calibration_cube.gcode")
        qid = rb.queue.first()["id"]
        assert ro.get("/api/queue").status_code == 200                                                  # looking is fine
        for method, path, body in (("post", "/api/queue", {"file": "calibration_cube.gcode"}), ("post", "/api/queue/start", {"confirm": True}),
                                   ("post", f"/api/queue/{qid}/move", {"direction": "down"}), ("delete", f"/api/queue/{qid}", None)):
            r = getattr(ro, method)(path, headers=H, **({"json": body} if body is not None else {}))
            assert r.status_code == 403, (path, r.status_code)
        assert len(rb.queue.view()["items"]) == 1 and not [c for c in rb.calls if c[0] == "print"]


# ---------------------------------------------------------------- the page


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_page_shows_the_queue_and_confirms_before_starting():
    r = subprocess.run(["node", str(ROOT / "tests/js/queue_check.js"), str(APP_JS)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "queue ok" in r.stdout
    js = APP_JS.read_text(encoding="utf-8")
    html = (ROOT / "ad5x_monitor" / "ffdash" / "static" / "index.html").read_text(encoding="utf-8")
    assert 'id="card-queue"' in html and 'id="queue-start"' in html and 'id="queue-list"' in html
    assert "control-only" in html[html.index('id="queue-start"') - 120: html.index('id="queue-start"')]                 # hidden in read-only mode
    assert js.index('confirmDialog("Start the next print"') < js.index('api("api/queue/start"')                        # the person says yes first
    for needle in ('startPrintFlow(f, null, "queue")', 'api("api/queue"', "syncQueueButton()", "IDLE.includes(st.state)"):
        assert needle in js, needle
