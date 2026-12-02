"""One backup file for spools, maintenance and the print history: make it, check it, restore it."""
import copy
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash import backup  # noqa: E402
from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.maintenance import MaintenanceStore  # noqa: E402
from ffdash.server import create_app  # noqa: E402
from ffdash.spools import SpoolStore  # noqa: E402
from ffdash.store import DataStore  # noqa: E402

H = {"X-FF-Request": "1"}
T = 1_800_000_000


def parts(tmp_path=None):
    ds = DataStore(tmp_path)
    return SpoolStore(tmp_path), MaintenanceStore(ds), ds


def fill(sp, mt, ds):
    a = sp.create({"name": "Black", "material": "PLA", "initial_g": 1000, "price": 20, "color": "#101010"}, T)
    sp.create({"name": "Red", "material": "PETG", "initial_g": 800, "color": "#ff0000"}, T + 1)
    sp.load_into(a["id"], 2)
    mt.create("Replace the hotend", 120)
    mt.add_seconds(5 * 3600)
    ds.add_print({"ended": T, "started": T - 600, "file": "a.3mf", "result": "finished", "duration_s": 600, "progress": 100, "filament_g": 12.5,
                  "filament_cost": 0.25, "mapping": {"0": 2}})
    ds.add_print({"ended": T + 900, "started": T + 100, "file": "b.3mf", "result": "cancelled", "duration_s": 800, "progress": 40, "filament_g": 3.0})
    return a


def test_a_backup_restores_everything_into_empty_stores(tmp_path):
    sp, mt, ds = parts(tmp_path / "a")
    a = fill(sp, mt, ds)
    data = json.loads(json.dumps(backup.make(sp, mt, ds, T)))                         # as it travels through a file
    assert data["kind"] == "ad5x-monitor-backup" and data["v"] == 1 and data["created"] == T
    sp2, mt2, ds2 = parts(tmp_path / "b")
    assert backup.restore(data, sp2, mt2, ds2) == {"spools": 2, "jobs": len(mt.tasks), "prints": 2}
    assert {s["name"] for s in sp2.view()["spools"]} == {"Black", "Red"}
    black = sp2.get(a["id"])
    assert black["slot"] == 2 and black["price"] == 20 and black["remaining_g"] == 1000 and black["color"] == "#101010"
    assert mt2.total_s == 5 * 3600 and any(t["name"] == "Replace the hotend" and t["every_h"] == 120 for t in mt2.tasks)
    prints = ds2.all_prints()
    assert [p["file"] for p in prints] == ["a.3mf", "b.3mf"] and prints[0]["mapping"] == {"0": 2} and prints[0]["filament_cost"] == 0.25
    sp3, mt3, ds3 = parts(tmp_path / "b")                                              # and it was saved, so it survives a restart
    assert len(sp3.view()["spools"]) == 2 and mt3.total_s == 5 * 3600 and len(ds3.all_prints()) == 2


def test_restoring_replaces_what_was_there_and_keeps_an_undo_copy_of_the_spools(tmp_path):
    sp, mt, ds = parts(tmp_path / "a")
    fill(sp, mt, ds)
    data = backup.make(sp, mt, ds, T)
    sp.create({"name": "Extra", "material": "ABS", "initial_g": 500}, T + 5)
    mt.add_seconds(3600)
    ds.add_print({"ended": T + 5000, "started": T + 4000, "file": "c.3mf", "result": "failed", "duration_s": 1000, "progress": 5, "filament_g": 1})
    assert backup.restore(copy.deepcopy(data), sp, mt, ds) == {"spools": 2, "jobs": len(mt.tasks), "prints": 2}
    assert {s["name"] for s in sp.view()["spools"]} == {"Black", "Red"}                # the extra spool is gone
    assert mt.total_s == 5 * 3600 and [p["file"] for p in ds.all_prints()] == ["a.3mf", "b.3mf"]
    assert any(b["spools"] == 3 for b in sp.backups())                                  # the spool list as it was is recoverable


def test_a_bad_file_is_refused_and_changes_nothing(tmp_path):
    sp, mt, ds = parts(tmp_path)
    fill(sp, mt, ds)
    good = backup.make(sp, mt, ds, T)
    before = (json.dumps(sp.export_all(), sort_keys=True), json.dumps(mt.export_all(), sort_keys=True), json.dumps(ds.all_prints()))
    broken = []
    for edit in (lambda d: d.pop("kind"), lambda d: d.update(kind="something-else"), lambda d: d.update(v=2), lambda d: d.update(v="1"),
                 lambda d: d.update(spools=[]), lambda d: d.update(spools={"spools": "no"}), lambda d: d["spools"].update(spools=[{}] * 301),
                 lambda d: d.update(maintenance=[]), lambda d: d.update(maintenance={"total_s": "x"}), lambda d: d["maintenance"].update(tasks="no"),
                 lambda d: d.update(prints={}), lambda d: d.update(prints=[{}] * 5001), lambda d: d.pop("prints")):
        d = copy.deepcopy(good)
        edit(d)
        broken.append(d)
    for notdict in (None, [], "x", 5):
        broken.append(notdict)
    for d in broken:
        with pytest.raises(backup.BackupError):
            backup.restore(d, sp, mt, ds)
    after = (json.dumps(sp.export_all(), sort_keys=True), json.dumps(mt.export_all(), sort_keys=True), json.dumps(ds.all_prints()))
    assert after == before


def test_unusable_records_inside_a_good_backup_are_skipped_not_fatal():
    sp, mt, ds = parts()
    fill(sp, mt, ds)
    data = backup.make(sp, mt, ds, T)
    data["spools"]["spools"].append({"id": "nothex", "name": "bad"})
    data["spools"]["spools"].append("junk")
    data["prints"] += [{"ended": "x", "result": "finished"}, {"ended": T, "result": "melted"}, 7, {"result": "finished"}, {"ended": True, "result": "finished"}]
    assert backup.check(data) == {"spools": 2, "jobs": len(mt.tasks), "prints": 2}
    assert backup.restore(data, sp, mt, ds)["prints"] == 2 and len(ds.all_prints()) == 2


def test_print_records_keep_only_known_fields_of_the_right_type():
    rec = {"ended": T, "started": T - 10, "file": "x" * 1000, "result": "finished", "duration_s": 10, "progress": 100, "filament_g": 1.0,
           "evil": "<script>", "error_code": 5, "filament_cost": "free", "mapping": {"0": 9, "1": 3, "2": True}, "energy_cost": float("nan")}
    out = DataStore.clean_print(rec)
    assert out == {"ended": T, "started": T - 10, "file": "x" * 300, "result": "finished", "duration_s": 10, "progress": 100, "filament_g": 1.0,
                   "mapping": {"1": 3}}


# ---------------------------------------------------------------- the routes


def client(tmp_path=None, read_only=False):
    s = Settings(mock=True, poll_seconds=60, read_only=read_only, data_dir=str(tmp_path or ""))
    b = MockBackend(s)
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_download_then_restore_through_the_api(tmp_path):
    c, b = client(tmp_path / "x")
    with c:
        fill(b.spools, b.maintenance, b.store)
        r = c.get("/api/backup")
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"] and r.headers["cache-control"] == "no-store"
        data = r.json()
        assert data["kind"] == "ad5x-monitor-backup" and len(data["spools"]["spools"]) == 2 and len(data["prints"]) == 2
    c2, b2 = client(tmp_path / "y")
    with c2:
        assert c2.post("/api/backup/check", json=data, headers=H).json() == {"spools": 2, "jobs": len(data["maintenance"]["tasks"]), "prints": 2}
        assert len(b2.spools.view()["spools"]) == 0                                    # checking changes nothing
        assert c2.post("/api/backup/restore", json={"backup": data}, headers=H).status_code == 400          # must confirm
        assert len(b2.spools.view()["spools"]) == 0
        r = c2.post("/api/backup/restore", json={"backup": data, "confirm": True}, headers=H)
        assert r.status_code == 200 and r.json()["spools"] == 2 and r.json()["prints"] == 2
        assert len(b2.spools.view()["spools"]) == 2 and len(c2.get("/api/prints").json()["items"]) == 2
        assert c2.post("/api/backup/restore", json={"backup": {"kind": "x"}, "confirm": True}, headers=H).status_code == 422
        assert c2.post("/api/backup/check", json={"nope": 1}, headers=H).json()["detail"] == "This is not a backup file made by this app"


def test_restoring_needs_the_request_header_and_is_refused_in_read_only_mode(tmp_path):
    c, b = client(tmp_path / "x")
    with c:
        fill(b.spools, b.maintenance, b.store)
        data = c.get("/api/backup").json()
        assert c.post("/api/backup/restore", json={"backup": data, "confirm": True}).status_code == 403      # no CSRF header
        assert c.post("/api/backup/check", json=data).status_code == 403
    ro, rb = client(tmp_path / "x", read_only=True)
    with ro:
        assert ro.get("/api/backup").status_code == 200                                # reading is fine
        assert ro.post("/api/backup/restore", json={"backup": data, "confirm": True}, headers=H).status_code == 403
        assert ro.post("/api/backup/check", json=data, headers=H).status_code == 403
        assert len(rb.spools.view()["spools"]) == 2                                    # untouched


def test_the_page_has_backup_buttons_and_confirms_before_restoring():
    root = Path(__file__).parent.parent / "ad5x_monitor" / "ffdash" / "static"
    html, js = (root / "index.html").read_text(encoding="utf-8"), (root / "app.js").read_text(encoding="utf-8")
    assert 'id="backup-download" href="api/backup"' in html and 'id="backup-restore"' in html and 'id="backup-file"' in html
    assert "control-only" in html[html.index('id="backup-restore"') - 40: html.index('id="backup-restore"')]        # hidden in read-only mode
    chk, rst = js.index('api("api/backup/check"'), js.index('api("api/backup/restore"')
    assert chk < js.index("confirmDialog(\"Restore this backup?\"") < rst                # the check, then the user's yes, then the restore
