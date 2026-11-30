import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from ffdash.backend import MockBackend
from ffdash.config import Settings
from ffdash.events import Notifier
from ffdash.jobs import JobTracker
from ffdash.server import create_app
from ffdash.spools import MAX_SPOOLS, PLAN_WINDOW, SpoolError, SpoolStore
from ffdash.store import DataStore
from test_preview import make_3mf as make_3mf_png

H = {"X-FF-Request": "1"}
T = 1_800_000_000


def new(tmp_path=None, low=50.0):
    return SpoolStore(tmp_path, low_g=low)


def spool(store, material="PLA", initial=1000, **kw):
    return store.create({"material": material, "initial_g": initial, **kw}, now=T)


# ---------------------------------------------------------------- validation


def test_create_defaults_and_validation():
    s = new()
    a = spool(s, brand="eSun", name="Red PLA", color="#aabbcc", notes="dry box 2")
    assert a["remaining_g"] == 1000 and a["color"] == "#AABBCC" and a["slot"] is None and a["archived"] is False and len(a["id"]) == 8
    bad = [{"initial_g": 1000}, {"material": "PLA"}, {"material": "PLA;rm", "initial_g": 1}, {"material": "x" * 17, "initial_g": 1},
           {"material": "PLA", "initial_g": -1}, {"material": "PLA", "initial_g": 10001}, {"material": "PLA", "initial_g": "900"},
           {"material": "PLA", "initial_g": True}, {"material": "PLA", "initial_g": float("nan")},
           {"material": "PLA", "initial_g": 1, "color": "red"}, {"material": "PLA", "initial_g": 1, "color": "#12345"},
           {"material": "PLA", "initial_g": 1, "name": "x" * 41}, {"material": "PLA", "initial_g": 1, "name": "a\x00b"},
           {"material": "PLA", "initial_g": 1, "notes": "x" * 201}, {"material": "PLA", "initial_g": 1, "slot": 1},
           {"material": "PLA", "initial_g": 1, "id": "deadbeef"}, {"material": "PLA", "initial_g": 1, "archived": "yes"}]
    for data in bad:
        with pytest.raises(SpoolError):
            s.create(data)
    assert len(s.view()["spools"]) == 1


def test_update_delete_and_unknown_ids():
    s = new()
    a = spool(s)
    b = s.update(a["id"], {"remaining_g": 640.56, "name": "  Mine  "})
    assert b["remaining_g"] == 640.6 and b["name"] == "Mine" and b["initial_g"] == 1000
    for bad in ({"slot": 2}, {"id": "x"}, {"color": "blue"}, {"remaining_g": -5}):
        with pytest.raises(SpoolError):
            s.update(a["id"], bad)
    for sid in ("nope", "../../etc", "ZZZZZZZZ", "", "deadbeef"):
        with pytest.raises(SpoolError) as e:
            s.get(sid)
        assert e.value.status == 404
    s.delete(a["id"])
    assert s.view()["spools"] == []


def test_a_slot_holds_one_spool_and_archived_spools_cannot_be_loaded():
    s = new()
    a, b = spool(s), spool(s)
    s.load_into(a["id"], 2)
    assert s.in_slot(2)["id"] == a["id"]
    s.load_into(b["id"], 2)                                         # b takes slot 2, a is unloaded
    assert s.in_slot(2)["id"] == b["id"] and s.get(a["id"])["slot"] is None
    for bad in (0, 5, "1", 1.5, True):
        with pytest.raises(SpoolError):
            s.load_into(a["id"], bad)
    s.load_into(b["id"], None)
    assert s.in_slot(2) is None
    s.update(a["id"], {"archived": True})
    with pytest.raises(SpoolError) as e:
        s.load_into(a["id"], 1)
    assert e.value.status == 409
    s.load_into(b["id"], 3)
    s.update(b["id"], {"archived": True})
    assert s.get(b["id"])["slot"] is None                           # archiving unloads it


def test_spool_count_is_capped():
    s = new()
    for _ in range(MAX_SPOOLS):
        spool(s, initial=1)
    with pytest.raises(SpoolError) as e:
        spool(s)
    assert e.value.status == 409


# ---------------------------------------------------------------- persistence


def test_persists_across_restarts_with_private_permissions(tmp_path):
    s = new(tmp_path)
    a = spool(s, brand="B", color="#112233")
    s.load_into(a["id"], 3)
    s.update(a["id"], {"remaining_g": 500})
    again = new(tmp_path)
    got = again.get(a["id"])
    assert (got["brand"], got["slot"], got["remaining_g"], got["color"]) == ("B", 3, 500, "#112233")
    assert oct((tmp_path / "spools.json").stat().st_mode & 0o777) == "0o600"


def test_corrupt_or_hostile_files_are_survived(tmp_path):
    p = tmp_path / "spools.json"
    p.write_text("not json")
    assert new(tmp_path).view()["spools"] == []
    good = {"id": "0a0b0c0d", "material": "PLA", "initial_g": 800, "remaining_g": 700, "slot": 1, "color": "#FF0000", "created": 5}
    twin = {**good, "id": "1a1b1c1d", "material": "PETG"}               # claims the same slot: only one may keep it
    records = [good, twin, {"id": "../evil", "material": "PLA", "initial_g": 1}, {"id": "2a2b2c2d", "material": "bad;mat", "initial_g": 1},
               {"id": "3a3b3c3d", "material": "PLA", "initial_g": "lots"}, "junk", 7, {"id": "4a4b4c4d", "material": "ABS", "initial_g": 900, "slot": 9}]
    p.write_text(json.dumps({"v": 1, "spools": records, "usage": [{"t": 1}, "x"], "active": "garbage"}))
    s = new(tmp_path)
    ids = {x["id"] for x in s.view()["spools"]}
    assert ids == {"0a0b0c0d", "1a1b1c1d", "4a4b4c4d"}                    # bad records dropped, good ones kept
    assert sorted(x["slot"] is not None for x in s.view()["spools"]).count(True) == 1 and s.get("4a4b4c4d")["slot"] is None
    assert s.active is None
    p.write_bytes(b"x" * (2 * 1024 * 1024 + 10))
    assert new(tmp_path).view()["spools"] == []                          # oversized file is ignored, not parsed


def test_export_import_roundtrip_replace_and_validation():
    s = new()
    a = spool(s, brand="B", color="#123456", name="N")
    s.update(a["id"], {"remaining_g": 321})
    dump = json.loads(json.dumps(s.export()))
    assert all("low_sent" not in x for x in dump["spools"])
    t = new()
    assert t.import_(dump) == 1 and t.view()["spools"][0]["remaining_g"] == 321 and t.view()["spools"][0]["slot"] is None
    assert t.import_(dump) == 1 and len(t.view()["spools"]) == 2         # merge adds
    assert t.import_(dump, replace=True) == 1 and len(t.view()["spools"]) == 1
    for bad in ({}, {"spools": "x"}, {"spools": [1]}, {"spools": [{"material": "PLA"}]}, {"spools": [{}] * (MAX_SPOOLS + 1)}):
        with pytest.raises(SpoolError):
            t.import_(bad)
    assert len(t.view()["spools"]) == 1                                  # a rejected import changes nothing


# ---------------------------------------------------------------- charging a finished print


def loaded(s, slot, **kw):
    a = spool(s, **kw)
    s.load_into(a["id"], slot)
    return a


def rem(s, a):
    return s.get(a["id"])["remaining_g"]


def test_finished_print_with_a_plan_uses_the_planned_grams_per_slot():
    s = new()
    a, b = loaded(s, 1), loaded(s, 2, material="PETG", initial=500)
    s.set_plan("two.3mf", [{"slot": 1, "grams": 12.5}, {"slot": 2, "grams": 9.0}], now=T)
    s.bind("two.3mf", now=T + 30)
    out = s.apply_end("finished", 100, 21.0, 1, "two.3mf", now=T + 4000)
    assert (rem(s, a), rem(s, b)) == (987.5, 491.0)
    assert [(u["slot"], u["grams"], u["source"]) for u in out["used"]] == [(1, 12.5, "plan"), (2, 9.0, "plan")]
    assert s.view()["usage"][0]["file"] == "two.3mf" and s.active is None


@pytest.mark.parametrize("result,progress,expect", [("cancelled", 40, 5.0), ("failed", 100, 12.5), ("failed", 0, 0.0)])
def test_ended_early_prints_use_the_planned_grams_scaled_by_progress(result, progress, expect):
    s = new()
    a = loaded(s, 1)
    s.set_plan("p.3mf", [{"slot": 1, "grams": 12.5}], now=T)
    s.bind("p.3mf", now=T)
    s.apply_end(result, progress, 99, 1, "p.3mf", now=T)
    assert rem(s, a) == round(1000 - expect, 1)


def test_planned_slot_without_grams_uses_the_printers_estimate_only_for_a_single_color_print():
    s = new()
    a, b = loaded(s, 1), loaded(s, 2)
    s.set_plan("one.gcode", [{"slot": 1, "grams": None}], now=T); s.bind("one.gcode", now=T)
    s.apply_end("cancelled", 30, 7.3, 1, "one.gcode", now=T)              # the estimate is already "used so far": no extra scaling
    assert rem(s, a) == 992.7
    s.set_plan("two.gcode", [{"slot": 1, "grams": None}, {"slot": 2, "grams": None}], now=T); s.bind("two.gcode", now=T)
    s.apply_end("finished", 100, 20.0, 1, "two.gcode", now=T)             # two colours, no per-colour grams: do not guess
    assert (rem(s, a), rem(s, b)) == (992.7, 1000)


def test_a_slot_with_no_spool_is_skipped_and_stock_never_goes_negative():
    s = new()
    a = loaded(s, 1, initial=10)
    s.set_plan("x", [{"slot": 1, "grams": 25.0}, {"slot": 3, "grams": 5.0}], now=T); s.bind("x", now=T)
    out = s.apply_end("finished", 100, 30, 1, "x", now=T)
    assert rem(s, a) == 0 and [u["slot"] for u in out["used"]] == [1]


def test_prints_not_started_from_the_panel_charge_the_last_feeding_slot_with_the_printers_estimate():
    s = new()
    a, b = loaded(s, 1), loaded(s, 2)
    out = s.apply_end("finished", 100, 33.4, 2, "from_printer.3mf", now=T)
    assert rem(s, b) == 966.6 and rem(s, a) == 1000 and out["used"][0]["source"] == "estimate"
    assert s.apply_end("finished", 100, 0, 2, "f", now=T)["used"] == [] and s.apply_end("finished", 100, 10, 0, "f", now=T)["used"] == []
    assert s.apply_end("finished", 100, 10, 4, "f", now=T)["used"] == []                    # nothing loaded in slot 4


def test_plan_binding_rules():
    s = new()
    a = loaded(s, 1)
    s.set_plan("a.3mf", [{"slot": 1, "grams": 10.0}], now=T)
    s.bind("other.3mf", now=T + 10)                                        # a different file started: plan is not used
    assert s.active is None and s.plan is None
    s.apply_end("finished", 100, 4.0, 1, "other.3mf", now=T)
    assert rem(s, a) == 996.0                                              # fell back to the estimate
    s.set_plan("a.3mf", [{"slot": 1, "grams": 10.0}], now=T)
    s.bind("a.3mf", now=T + PLAN_WINDOW + 1)                               # started long after the panel sent it
    assert s.active is None
    s.set_plan("a.3mf", [{"slot": 1, "grams": 10.0}], now=T); s.bind("a.3mf", now=T + 5); s.apply_end("finished", 100, 0, 1, "a.3mf", now=T)
    assert rem(s, a) == 986.0
    s.bind("a.3mf", now=T + 9000)                                          # a reprint from the printer: the plan was consumed
    assert s.active is None
    s.set_plan("z", [{"slot": 9, "grams": 1}, {"slot": "1", "grams": 1}], now=T)
    assert s.plan is None                                                  # invalid slots are dropped


def test_an_active_plan_survives_a_restart_mid_print(tmp_path):
    s = new(tmp_path)
    a = loaded(s, 1)
    s.set_plan("p.3mf", [{"slot": 1, "grams": 20.0}], now=T); s.bind("p.3mf", now=T)
    again = new(tmp_path)
    assert again.active and again.active["file"] == "p.3mf"
    again.apply_end("finished", 100, 0, 1, "p.3mf", now=T)
    assert new(tmp_path).get(a["id"])["remaining_g"] == 980.0


# ---------------------------------------------------------------- low spool


def test_low_alert_once_per_spool_until_it_is_refilled_and_can_be_turned_off():
    s = new(low=100)
    a = loaded(s, 1, initial=130)
    low = []
    for _ in range(3):
        s.set_plan("p", [{"slot": 1, "grams": 15.0}], now=T); s.bind("p", now=T)
        low += s.apply_end("finished", 100, 0, 1, "p", now=T)["low"]
    assert rem(s, a) == 85 and [x["id"] for x in low] == [a["id"]]         # crossed 100 g once; later prints do not repeat it
    s.update(a["id"], {"remaining_g": 600})
    s.set_plan("p", [{"slot": 1, "grams": 520.0}], now=T); s.bind("p", now=T)
    assert len(s.apply_end("finished", 100, 0, 1, "p", now=T)["low"]) == 1   # refilled, so it can warn again
    off = new(low=0)
    b = loaded(off, 1, initial=5)
    off.set_plan("p", [{"slot": 1, "grams": 4.0}], now=T); off.bind("p", now=T)
    assert off.apply_end("finished", 100, 0, 1, "p", now=T)["low"] == []


# ---------------------------------------------------------------- through the real job tracker


class Capture(Notifier):
    def __init__(self):
        super().__init__("http://x/y")
        self.sent = []

    async def send(self, event):
        self.sent.append(event)
        return True


def status(state, t, file="two.3mf", slot=1, progress=50.0, grams=8.0):
    return {"state": state, "updated_at": T + t, "file": file, "name": "Shop", "progress": progress, "layer": 5, "total_layers": 10,
            "elapsed_s": 600, "error_code": "", "filament": {"weight_g": grams},
            "temps": {"nozzle": {"current": 200.0, "target": 0}, "bed": {"current": 25.0, "target": 0}, "chamber": None},
            "station": {"current_slot": slot, "loading_slot": 0, "slots": [{"id": 1, "name": "PLA", "color": "#F00", "has_filament": True}]}}


def test_tracker_charges_the_spool_and_sends_spool_low_once():
    async def go():
        s = new(low=100)
        a = loaded(s, 1, initial=110, name="Red PLA")
        cap = Capture()
        tr = JobTracker(cap, DataStore(None), spools=s)
        s.set_plan("two.3mf", [{"slot": 1, "grams": 12.5}])
        for t, st_ in enumerate([status("ready", 0), status("printing", 10), status("printing", 20), status("completed", 30, progress=100)]):
            tr.process(st_)
            await asyncio.sleep(0)
        await asyncio.sleep(0.05)
        return s, a, cap.sent

    s, a, sent = asyncio.run(go())
    assert rem(s, a) == 97.5
    low = [e for e in sent if e["event"] == "spool_low"]
    assert [e["event"] for e in sent] == ["started", "finished", "spool_low"]          # the print's own alert comes first
    assert len(low) == 1 and low[0]["spool"] == "Red PLA" and low[0]["slot"] == 1 and low[0]["remaining_g"] == 97.5 and low[0]["threshold_g"] == 100


def test_tracker_without_a_plan_uses_the_slot_that_was_feeding_and_the_printer_estimate():
    async def go():
        s = new()
        a = loaded(s, 1)
        tr = JobTracker(Capture(), DataStore(None), spools=s)
        for st_ in [status("ready", 0, slot=0), status("printing", 10, slot=1), status("printing", 20, slot=1, grams=15.0),
                    status("completed", 30, slot=0, progress=0, grams=0)]:         # the printer zeroes everything at the end
            tr.process(st_)
        return s, a

    s, a = asyncio.run(go())
    assert rem(s, a) == 985.0                                                     # 15 g estimate, charged to slot 1


# ---------------------------------------------------------------- API


def client(tmp_path=None, **kw):
    s = Settings(mock=True, poll_seconds=0.05, data_dir=str(tmp_path) if tmp_path else "", **kw)
    b = MockBackend(s)
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_spool_api_crud_validation_and_loading(tmp_path):
    c, b = client(tmp_path)
    with c:
        r = c.post("/api/spools", json={"material": "PETG", "initial_g": 750, "brand": "Acme", "color": "#00ff00"}, headers=H)
        assert r.status_code == 200
        sid = r.json()["id"]
        assert c.get("/api/spools").json()["spools"][0]["brand"] == "Acme"
        assert c.put(f"/api/spools/{sid}", json={"remaining_g": 400.4}, headers=H).json()["remaining_g"] == 400.4
        for body in ({"material": "PLA"}, {"material": "PLA", "initial_g": 5, "color": "x"}, {"material": "PLA", "initial_g": 5, "slot": 1}, []):
            assert c.post("/api/spools", json=body, headers=H).status_code in (400, 422), body
        assert c.post("/api/spools", content=b"not json", headers=H).status_code == 400
        assert c.put("/api/spools/zzzzzzzz", json={"name": "x"}, headers=H).status_code == 404
        assert c.post(f"/api/spools/{sid}/load", json={"slot": 2}, headers=H).json()["slot"] == 2
        assert c.post(f"/api/spools/{sid}/load", json={"slot": 9}, headers=H).status_code == 422
        assert c.post(f"/api/spools/{sid}/load", json={}, headers=H).status_code == 422
        assert c.post(f"/api/spools/{sid}/load", json={"slot": None}, headers=H).json()["slot"] is None
        assert c.post("/api/spools", json={"material": "PLA", "initial_g": 5}).status_code == 403            # CSRF header
        assert c.delete(f"/api/spools/{sid}", headers=H).status_code == 200 and c.get("/api/spools").json()["spools"] == []


def test_spool_api_body_limits_read_only_and_login(tmp_path):
    c, b = client(tmp_path)
    with c:
        assert c.post("/api/spools", content=b'{"material":"PLA","initial_g":5,"notes":"' + b"x" * 20000 + b'"}', headers=H).status_code == 413
        assert c.post("/api/spools/import", content=b"{" + b" " * (1024 * 1024 + 10) + b"}", headers=H).status_code == 413
    ro, rb = client(read_only=True)
    with ro:
        for call in (lambda: ro.post("/api/spools", json={"material": "PLA", "initial_g": 5}, headers=H),
                     lambda: ro.put("/api/spools/aaaaaaaa", json={"name": "x"}, headers=H),
                     lambda: ro.delete("/api/spools/aaaaaaaa", headers=H),
                     lambda: ro.post("/api/spools/aaaaaaaa/load", json={"slot": 1}, headers=H),
                     lambda: ro.post("/api/spools/import", json={"spools": []}, headers=H)):
            assert call().status_code == 403
        assert ro.get("/api/spools").status_code == 200                                                      # viewing is fine
    locked = TestClient(create_app(Settings(mock=True, password="correct-horse"), MockBackend(Settings(mock=True))), base_url="http://localhost")
    with locked:
        assert locked.get("/api/spools").status_code == 401 and locked.get("/api/spools/export").status_code == 401


def test_export_and_import_over_the_api():
    c, b = client()
    with c:
        for m in ("PLA", "PETG"):
            c.post("/api/spools", json={"material": m, "initial_g": 800}, headers=H)
        r = c.get("/api/spools/export")
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"] and len(r.json()["spools"]) == 2
        dump = r.json()
        assert c.post("/api/spools/import", json=dump, headers=H).json()["imported"] == 2 and len(c.get("/api/spools").json()["spools"]) == 4
        assert c.post("/api/spools/import", json={**dump, "replace": True}, headers=H).status_code == 400           # needs confirm
        assert c.post("/api/spools/import", json={**dump, "replace": True, "confirm": True}, headers=H).status_code == 200
        assert len(c.get("/api/spools").json()["spools"]) == 2
        assert c.post("/api/spools/import", json={"spools": [{"material": "x;"}]}, headers=H).status_code == 422


def wait_for(fn, tries=60):
    for _ in range(tries):
        if fn():
            return True
        time.sleep(0.05)
    return False


def test_upload_and_print_charges_the_loaded_spools_when_the_print_finishes():
    c, b = client()
    with c:
        b.state = "ready"
        ids = []
        for slot in (1, 2):
            sid = c.post("/api/spools", json={"material": "PLA", "initial_g": 500, "name": f"spool{slot}"}, headers=H).json()["id"]
            c.post(f"/api/spools/{sid}/load", json={"slot": slot}, headers=H)
            ids.append(sid)
        time.sleep(0.3)                                                    # let the tracker see the idle printer
        info = c.put("/api/uploads", params={"name": "two.3mf"}, content=make_3mf_png(layers=3), headers=H).json()
        assert [t["used_g"] for t in info["tools"]] == [5.0, 5.0]
        ok = c.post(f"/api/uploads/{info['id']}/send", json={"start": True, "leveling": True, "confirm": True, "mapping": {"0": 1, "1": 2}}, headers=H)
        assert ok.status_code == 200 and b.state == "printing"
        assert wait_for(lambda: b.spools.active is not None)               # the start was seen and the plan bound
        b.state = "completed"
        assert wait_for(lambda: b.spools.active is None)
        got = {s["id"]: s["remaining_g"] for s in c.get("/api/spools").json()["spools"]}
        assert got == {ids[0]: 495.0, ids[1]: 495.0}
        assert [u["grams"] for u in c.get("/api/spools").json()["usage"]] == [5.0, 5.0]


def test_start_from_the_printers_file_list_charges_by_the_files_own_weights():
    c, b = client()
    with c:
        b.state = "ready"
        a = c.post("/api/spools", json={"material": "PLA", "initial_g": 500}, headers=H).json()["id"]
        d = c.post("/api/spools", json={"material": "PLA", "initial_g": 500}, headers=H).json()["id"]
        c.post(f"/api/spools/{a}/load", json={"slot": 1}, headers=H); c.post(f"/api/spools/{d}/load", json={"slot": 2}, headers=H)
        time.sleep(0.3)
        r = c.post("/api/print", json={"file": "benchy_4color.gcode", "confirm": True, "mapping": {"0": 1, "1": 2}}, headers=H)
        assert r.status_code == 200
        assert wait_for(lambda: b.spools.active is not None)
        b.state = "cancelled"                                              # stopped part-way (the mock job is at 0%)
        assert wait_for(lambda: b.spools.active is None)
        assert {s["id"]: s["remaining_g"] for s in c.get("/api/spools").json()["spools"]} == {a: 500.0, d: 500.0}   # 0% done: nothing charged


def test_a_failed_start_leaves_no_plan_behind():
    c, b = client()
    with c:
        b.state = "ready"
        r = c.post("/api/print", json={"file": "benchy_4color.gcode", "confirm": True, "mapping": {"0": 1, "1": 4}}, headers=H)   # slot 4 is empty
        assert r.status_code == 409 and b.spools.plan is None


def test_page_wiring_for_spools_and_the_request_helper():
    """The edit/archive buttons use PUT; the helper must send the verb it is given (it once sent every body as POST)."""
    import re
    from pathlib import Path

    root = Path(__file__).parent.parent / "ad5x_monitor/ffdash/static"
    js, html = (root / "app.js").read_text(), (root / "index.html").read_text()
    helper = js[js.index("async function api("):js.index("const res = await fetch(path, opts);")]
    assert "opts.method = method || \"POST\"" in helper and "X-FF-Request" in helper
    for needle in ('id="card-spools"', 'id="spools"', 'id="spool-add"', 'id="spool-export"', 'id="spool-import-file"'):
        assert needle in html, needle
    for needle in ("api/spools", "needsBlock", "spool-line", "loadSpools"):
        assert needle in js, needle
    for sink in (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert sink not in js, sink
    for verb in re.findall(r'api\(`?"?api/spools[^,]*, [^)]*"(PUT|DELETE)"', js):
        assert verb in ("PUT", "DELETE")


# ---------------------------------------------------------------- where it was bought (purchase_url)


GOOD_URLS = ["https://www.example.com/products/petg-1kg", "http://shop.example.org/a?b=1&c=2#frag", "https://example.com:8443/x", "  https://example.com/trimmed  "]
BAD_URLS = ["javascript:alert(1)", "JAVASCRIPT:alert(1)", "data:text/html,<script>1</script>", "file:///etc/passwd", "ftp://example.com/x",
            "https://user:pw@example.com/", "https://user@example.com/", "//example.com/x", "example.com/no-scheme", "https://", "http:///nohost",
            "https://exa mple.com/", "https://example.com/a b", "https://example.com/\x00", "https://example.com/" + "a" * 300, 5, None, ["https://x.com"]]


def test_purchase_url_accepts_only_plain_http_links():
    s = new()
    for url in GOOD_URLS:
        assert spool(s, purchase_url=url)["purchase_url"] == url.strip()
    for url in BAD_URLS:
        with pytest.raises(SpoolError):
            spool(s, purchase_url=url)
    a = spool(s)
    assert a["purchase_url"] == ""                                              # optional
    assert s.update(a["id"], {"purchase_url": "https://example.com/p"})["purchase_url"] == "https://example.com/p"
    assert s.update(a["id"], {"purchase_url": ""})["purchase_url"] == ""        # can be cleared
    for url in BAD_URLS:
        with pytest.raises(SpoolError):
            s.update(a["id"], {"purchase_url": url})
    assert s.get(a["id"])["purchase_url"] == ""


def test_purchase_url_persists_exports_imports_and_old_files_still_load(tmp_path):
    s = new(tmp_path)
    a = spool(s, purchase_url="https://example.com/petg")
    assert new(tmp_path).get(a["id"])["purchase_url"] == "https://example.com/petg"
    dump = s.export()
    assert dump["spools"][0]["purchase_url"] == "https://example.com/petg"
    t = new()
    t.import_(dump)
    assert t.view()["spools"][0]["purchase_url"] == "https://example.com/petg"
    bad = json.loads(json.dumps(dump))
    bad["spools"][0]["purchase_url"] = "javascript:alert(1)"
    with pytest.raises(SpoolError):
        new().import_(bad)                                                       # a hostile import is refused, not stored
    old = {"id": "0a0b0c0d", "material": "PETG", "initial_g": 800, "remaining_g": 700, "created": 5}        # a file from before this field existed
    (tmp_path / "spools.json").write_text(json.dumps({"v": 1, "spools": [old]}))
    assert new(tmp_path).get("0a0b0c0d")["purchase_url"] == ""
    # a hand-edited file with a hostile link: that record is dropped, the rest survive
    evil = {**old, "id": "1a1b1c1d", "purchase_url": "javascript:alert(1)"}
    (tmp_path / "spools.json").write_text(json.dumps({"v": 1, "spools": [old, evil]}))
    assert {x["id"] for x in new(tmp_path).view()["spools"]} == {"0a0b0c0d"}


def test_the_low_spool_alert_carries_the_link_so_a_notification_can_offer_a_reorder():
    async def go():
        s = new(low=100)
        a = loaded(s, 1, initial=110, name="Blue PETG", material="PETG", purchase_url="https://example.com/petg")
        cap = Capture()
        tr = JobTracker(cap, DataStore(None), spools=s)
        s.set_plan("two.3mf", [{"slot": 1, "grams": 20.0}])
        for st_ in [status("ready", 0), status("printing", 10), status("completed", 30, progress=100)]:
            tr.process(st_)
            await asyncio.sleep(0)
        await asyncio.sleep(0.05)
        return [e for e in cap.sent if e["event"] == "spool_low"]

    low = asyncio.run(go())
    assert len(low) == 1 and low[0]["purchase_url"] == "https://example.com/petg" and low[0]["material"] == "PETG"


def test_purchase_url_over_the_api():
    c, b = client()
    with c:
        ok = c.post("/api/spools", json={"material": "PETG", "initial_g": 1000, "purchase_url": "https://example.com/petg"}, headers=H)
        assert ok.status_code == 200 and ok.json()["purchase_url"] == "https://example.com/petg"
        for url in ("javascript:alert(1)", "data:text/html,x", "https://u:p@example.com/"):
            assert c.post("/api/spools", json={"material": "PETG", "initial_g": 1, "purchase_url": url}, headers=H).status_code == 422
            assert c.put(f"/api/spools/{ok.json()['id']}", json={"purchase_url": url}, headers=H).status_code == 422
        assert c.get("/api/spools").json()["spools"][0]["purchase_url"] == "https://example.com/petg"


def test_material_is_a_real_dropdown_and_links_open_safely():
    from pathlib import Path

    js = (Path(__file__).parent.parent / "ad5x_monitor/ffdash/static/app.js").read_text()
    assert "datalist" not in js and "list:" not in js         # a pre-filled text box + datalist only suggests values matching what is typed
    assert js.count("materialField(") >= 3                      # defined once, used in the spool and slot dialogs
    assert '"PETG"' in js and "__other" in js
    assert 'rel: "noopener noreferrer"' in js and 'target: "_blank"' in js and "safeUrl(sp.purchase_url)" in js
    assert 'x.protocol === "https:" || x.protocol === "http:"' in js
