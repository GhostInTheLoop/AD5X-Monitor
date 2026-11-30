import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import run
from ffdash.backend import MockBackend
from ffdash.config import Settings
from ffdash.server import create_app
from ffdash.spools import BACKUP_EVERY, BACKUPS_KEPT, SpoolError, SpoolStore

H = {"X-FF-Request": "1"}
T = 1_800_000_000
is_root = os.geteuid() == 0


def mk(tmp_path, t=T):
    s = SpoolStore(tmp_path)
    s._clock = lambda: s.now
    s.now = t
    return s


def add(s, name="x", material="PLA", grams=1000):
    return s.create({"material": material, "initial_g": grams, "name": name}, now=getattr(s, "now", None))


def names(s):
    return sorted(x["name"] for x in s.view()["spools"])


def counts(s):
    return [b["spools"] for b in s.backups()]


# ---------------------------------------------------------------- when backups are made


def test_backups_follow_changes_but_not_too_often(tmp_path):
    s = mk(tmp_path)
    add(s, "a")
    assert s.backups() == []                                         # nothing to back up yet: the file is brand new
    s.now += 1
    add(s, "b")
    assert counts(s) == [1]                                          # the state before this change (just "a")
    s.now += 60
    add(s, "c")
    assert counts(s) == [1]                                          # within the interval: no new backup
    s.now += BACKUP_EVERY + 1
    add(s, "d")
    assert counts(s) == [3, 1]                                       # newest first; holds the state before "d"


def test_destructive_changes_always_back_up_first(tmp_path):
    s = mk(tmp_path)
    a, b = add(s, "a"), add(s, "b")
    s.now += 5
    s.delete(b["id"])                                                # well inside the interval, but it is a deletion
    newest = s.backups()[0]
    assert newest["spools"] == 2
    s.restore(newest["id"])
    assert names(s) == ["a", "b"]                                    # the deleted spool is back
    s.now += 5
    s.import_({"spools": [{"material": "PETG", "initial_g": 5, "name": "imported"}]}, replace=True, now=s.now)
    assert names(s) == ["imported"] and s.backups()[0]["spools"] == 2    # replacing everything is undoable too


def test_only_the_newest_backups_are_kept(tmp_path):
    s = mk(tmp_path)
    add(s, "a")
    for _ in range(BACKUPS_KEPT + 6):
        s.now += 1
        s._backup(force=True)
    ids = [b["id"] for b in s.backups()]
    assert len(ids) == BACKUPS_KEPT and ids == sorted(ids, reverse=True)
    assert ids[0] == time.strftime("%Y%m%d-%H%M%S", time.gmtime(s.now))             # the newest ones survived, not the oldest


def test_two_backups_in_the_same_second_do_not_overwrite_each_other(tmp_path):
    s = mk(tmp_path)
    add(s, "a")
    s.now += 1
    s._backup(force=True)
    s._backup(force=True)
    base = time.strftime("%Y%m%d-%H%M%S", time.gmtime(s.now))
    assert [b["id"] for b in s.backups()] == [base + "-1", base]


def test_a_damaged_file_is_never_copied_over_good_backups(tmp_path):
    s = mk(tmp_path)
    add(s, "a"); s.now += 1; add(s, "b")
    good = s.backups()
    on_disk = sorted(p.name for p in (tmp_path / "backups").iterdir())
    (tmp_path / "spools.json").write_text("garbage{")
    s.now += BACKUP_EVERY + 5
    s._backup(force=True)
    assert s.backups() == good
    assert sorted(p.name for p in (tmp_path / "backups").iterdir()) == on_disk       # no garbage file was written either


def test_backup_files_are_private(tmp_path):
    s = mk(tmp_path)
    add(s, "a"); s.now += 1; add(s, "b")
    folder = tmp_path / "backups"
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in folder.iterdir())
    assert not [p for p in folder.iterdir() if p.name.startswith(".backup-")]            # no temp files left behind


def test_a_backup_problem_never_blocks_saving(tmp_path, monkeypatch, caplog):
    s = mk(tmp_path)
    add(s, "a")
    s.now += 1
    monkeypatch.setattr(shutil, "copyfile", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with caplog.at_level(logging.WARNING, logger="ffdash.spools"):
        add(s, "b")
    assert names(SpoolStore(tmp_path)) == ["a", "b"]                 # the real save still happened
    assert "Could not make a backup" in caplog.text and s.health.mode == "disk"     # warned, but not reported as lost data


# ---------------------------------------------------------------- automatic recovery


def prepared(tmp_path):
    s = mk(tmp_path)
    add(s, "a"); s.now += 1; add(s, "b"); s.now += BACKUP_EVERY + 1; add(s, "c")      # backups with 1 and 2 spools, file has 3
    return s


def test_a_corrupt_file_is_restored_from_the_newest_valid_backup(tmp_path):
    s = prepared(tmp_path)
    newest = sorted((tmp_path / "backups").iterdir())[-1]
    newest.write_text("{ not json")                                  # the newest backup is damaged too
    (tmp_path / "spools.json").write_text('{"spools": [ truncated')
    back = SpoolStore(tmp_path)
    assert names(back) == ["a"]                                      # fell through to the next valid backup (1 spool)
    assert back.notice and "restored from the backup" in back.notice and back.view()["notice"] == back.notice
    assert (tmp_path / "spools.json.corrupt").read_text().startswith('{"spools": [ truncated')   # kept for inspection
    assert names(SpoolStore(tmp_path)) == ["a"]                      # the main file was rewritten and is valid again
    assert SpoolStore(tmp_path).notice is None                       # the notice is shown once, not forever


@pytest.mark.parametrize("content", ["[]", '{"spools": "x"}', '"junk"', "", "null", '{"spools": 7}', '{"nothing": []}'])
def test_a_file_that_is_not_a_spool_file_counts_as_damaged(tmp_path, content):
    prepared(tmp_path)
    (tmp_path / "spools.json").write_text(content)
    back = SpoolStore(tmp_path)
    assert names(back) == ["a", "b"] and back.notice                                 # restored from the newest valid backup


def test_an_oversized_file_counts_as_damaged(tmp_path):
    prepared(tmp_path)
    (tmp_path / "spools.json").write_bytes(b"x" * (2 * 1024 * 1024 + 5))
    assert names(SpoolStore(tmp_path)) == ["a", "b"]


def test_a_missing_file_with_backups_is_restored_but_a_fresh_install_is_not_alarming(tmp_path):
    prepared(tmp_path)
    (tmp_path / "spools.json").unlink()
    back = SpoolStore(tmp_path)
    assert names(back) == ["a", "b"] and back.notice and "restored" in back.notice
    fresh = SpoolStore(tmp_path / "brand-new")
    assert names(fresh) == [] and fresh.notice is None


def test_everything_damaged_starts_empty_without_crashing(tmp_path):
    prepared(tmp_path)
    for p in (tmp_path / "backups").iterdir():
        p.write_text("nope")
    (tmp_path / "spools.json").write_text("nope")
    back = SpoolStore(tmp_path)
    assert names(back) == [] and back.notice is None
    assert (tmp_path / "spools.json.corrupt").exists()
    add(back, "new")                                                 # and it keeps working
    assert names(SpoolStore(tmp_path)) == ["new"]


# ---------------------------------------------------------------- manual restore


def test_restore_replaces_the_list_clears_the_job_plan_and_can_be_undone(tmp_path):
    s = prepared(tmp_path)
    assert s.view()["spools"].__len__() == 3
    one = [b for b in s.backups() if b["spools"] == 1][0]
    a = s.view()["spools"][0]
    s.load_into(a["id"], 1); s.set_plan("f.3mf", [{"slot": 1, "grams": 5.0}], now=s.now); s.bind("f.3mf", now=s.now)
    assert s.active
    assert s.restore(one["id"]) == 1 and len(s.view()["spools"]) == 1
    assert s.active is None and s.plan is None
    assert max(counts(s)) == 3                                       # the 3-spool list was backed up first
    newest_three = [b for b in s.backups() if b["spools"] == 3][0]
    s.restore(newest_three["id"])
    assert len(s.view()["spools"]) == 3                              # undone


def test_restore_rejects_bad_ids_and_cleans_hostile_content(tmp_path):
    s = prepared(tmp_path)
    for bad in ("../x", "..", "20260101-000000/../../x", "nope", "", None, 5, "20260101-000000", "20260101-000000.json", "x" * 500):
        with pytest.raises(SpoolError) as e:
            s.restore(bad)
        assert e.value.status == 404, bad
    target = s.backups()[0]
    path = tmp_path / "backups" / f"spools-{target['id']}.json"
    data = json.loads(path.read_text())
    data["spools"].append({"id": "deadbeef", "material": "PLA", "initial_g": 5, "purchase_url": "javascript:alert(1)"})
    data["spools"].append({"id": "cafebabe", "material": "PLA", "initial_g": 5, "slot": 99, "color": "#112233"})
    path.write_text(json.dumps(data))
    s.restore(target["id"])
    ids = {x["id"] for x in s.view()["spools"]}
    assert "deadbeef" not in ids and "cafebabe" in ids and s.get("cafebabe")["slot"] is None     # hostile record dropped, odd slot ignored
    path.unlink()
    with pytest.raises(SpoolError):
        s.restore(target["id"])                                      # a backup that has since disappeared


def test_a_traversal_id_cannot_reach_a_file_outside_the_backup_folder(tmp_path):
    s = prepared(tmp_path)
    before = names(s)
    secret = tmp_path / "secret.json"                                # a valid spool file that is NOT a backup
    secret.write_text(json.dumps({"spools": [{"id": "0a0b0c0d", "material": "ABS", "initial_g": 9, "name": "from-outside"}]}))
    (tmp_path / "backups" / "spools-x").mkdir()                      # makes "spools-x/../../secret.json" resolvable on disk
    for evil in ("x/../../secret", "x/../..//secret"):
        with pytest.raises(SpoolError) as e:
            s.restore(evil)
        assert e.value.status == 404
    assert names(s) == before


def test_memory_only_stores_have_no_backups():
    s = SpoolStore(None)
    add(s, "a"); s.delete(s.view()["spools"][0]["id"])
    assert s.backups() == []
    with pytest.raises(SpoolError):
        s.restore("20260101-000000")


# ---------------------------------------------------------------- over the API


def client(tmp_path, **kw):
    s = Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path), **kw)
    return TestClient(create_app(s, MockBackend(s)), base_url="http://localhost")


def test_backup_api_list_restore_and_guards(tmp_path):
    c = client(tmp_path)
    with c:
        ids = [c.post("/api/spools", json={"material": "PLA", "initial_g": 100, "name": n}, headers=H).json()["id"] for n in "ab"]
        assert c.delete(f"/api/spools/{ids[1]}", headers=H).status_code == 200                   # forces a backup
        listed = c.get("/api/spools/backups").json()["backups"]
        assert listed and listed[0]["spools"] == 2 and {"id", "t", "spools"} <= set(listed[0])
        assert c.post("/api/spools/restore", json={"id": listed[0]["id"]}, headers=H).status_code == 400          # needs confirm
        assert c.post("/api/spools/restore", json={"id": "../../etc", "confirm": True}, headers=H).status_code == 404
        assert c.post("/api/spools/restore", json={"id": listed[0]["id"], "confirm": True}).status_code == 403    # CSRF header
        ok = c.post("/api/spools/restore", json={"id": listed[0]["id"], "confirm": True}, headers=H)
        assert ok.status_code == 200 and ok.json()["restored"] == 2
        assert sorted(x["name"] for x in c.get("/api/spools").json()["spools"]) == ["a", "b"]
        assert c.post("/api/spools/restore", content=b"{" + b" " * 5000 + b"}", headers=H).status_code == 413
    ro = client(tmp_path, read_only=True)
    with ro:
        assert ro.get("/api/spools/backups").status_code == 200
        assert ro.post("/api/spools/restore", json={"id": listed[0]["id"], "confirm": True}, headers=H).status_code == 403
    locked = TestClient(create_app(Settings(mock=True, password="correct-horse", data_dir=str(tmp_path)),
                                   MockBackend(Settings(mock=True, data_dir=str(tmp_path)))), base_url="http://localhost")
    with locked:
        assert locked.get("/api/spools/backups").status_code == 401


def test_an_automatic_restore_is_reported_to_the_page(tmp_path):
    prepared(tmp_path)
    (tmp_path / "spools.json").write_text("{broken")
    c = client(tmp_path)
    with c:
        view = c.get("/api/spools").json()
        assert view["notice"] and "restored from the backup" in view["notice"] and sorted(x["name"] for x in view["spools"]) == ["a", "b"]


# ---------------------------------------------------------------- in the add-on's real setup


ADDON_BACKUPS = textwrap.dedent('''
    import json, os, sys
    sys.path.insert(0, sys.argv[1])
    import run
    from ffdash.spools import SpoolStore
    data = sys.argv[2]
    assert run.prepare_data_dir(data)
    run.drop_privileges()
    assert os.geteuid() == run.NOBODY
    s = SpoolStore(data)
    a = s.create({"material": "PETG", "initial_g": 1000, "name": "Blue PETG"})
    s.create({"material": "PLA", "initial_g": 1000, "name": "Red PLA"})
    s.delete(a["id"])                                  # forces a backup
    bid = s.backups()[0]["id"]
    s.restore(bid)                                     # and restoring works as the unprivileged user too
    print(json.dumps({"backups": len(s.backups()), "names": sorted(x["name"] for x in s.view()["spools"])}))
''')


@pytest.mark.skipif(not is_root, reason="needs root to drop privileges")
def test_backups_work_when_the_server_runs_as_nobody():
    root = Path(tempfile.mkdtemp(prefix="ffdash-addon-"))
    os.chmod(root, 0o755)
    try:
        data = root / "data" / "ffdash"
        out = subprocess.run([sys.executable, "-c", ADDON_BACKUPS, str(Path(run.__file__).parent), str(data)], capture_output=True, text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        info = json.loads(out.stdout.strip().splitlines()[-1])
        assert info["names"] == ["Blue PETG", "Red PLA"] and info["backups"] >= 2
        folder = data / "backups"
        assert folder.stat().st_uid == run.NOBODY and stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert all(p.stat().st_uid == run.NOBODY and stat.S_IMODE(p.stat().st_mode) == 0o600 for p in folder.iterdir())
        assert names(SpoolStore(data)) == ["Blue PETG", "Red PLA"]                                    # and they survive a restart
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_page_wiring_for_backups():
    root = Path(__file__).parent.parent / "ad5x_monitor/ffdash/static"
    js, html = (root / "app.js").read_text(), (root / "index.html").read_text()
    assert 'id="spool-backups"' in html and 'id="spool-notice"' in html
    assert "api/spools/backups" in js and "api/spools/restore" in js and "confirm: true" in js and "d.notice" in js
    for sink in (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert sink not in js, sink
