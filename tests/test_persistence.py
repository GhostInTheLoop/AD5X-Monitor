"""Saved data must really be saved in the add-on's setup (root-owned /data, server running as 'nobody'),
and a failure to save must be loud, never silent."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import run
from ffdash.backend import MockBackend
from ffdash.config import Settings
from ffdash.server import create_app
from ffdash.spools import SpoolStore
from ffdash.store import DataStore, StorageHealth

is_root = os.geteuid() == 0
needs_root = pytest.mark.skipif(not is_root, reason="needs root to change ownership and drop privileges")
H = {"X-FF-Request": "1"}


# ---------------------------------------------------------------- preparing the data folder


def test_prepare_data_dir_creates_a_private_folder(tmp_path):
    target = tmp_path / "data" / "ffdash"
    assert run.prepare_data_dir(str(target)) is True
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    if is_root:
        assert target.stat().st_uid == run.NOBODY and target.stat().st_gid == run.NOBODY      # the server's user can write here
    assert run.prepare_data_dir("") is True                                                    # no data folder configured: nothing to do


def test_prepare_data_dir_reports_failure_instead_of_pretending(tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    assert run.prepare_data_dir(str(blocker / "ffdash")) is False


@needs_root
def test_prepare_data_dir_hands_over_existing_files_but_never_follows_links(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("precious")
    folder = tmp_path / "ffdash"
    folder.mkdir()
    (folder / "spools.json").write_text("{}")
    (folder / "sub").mkdir()
    (folder / "sub" / "history.json").write_text("[]")
    os.symlink(outside, folder / "planted-link")                       # something an attacker-controlled app could leave behind
    assert run.prepare_data_dir(str(folder)) is True
    assert (folder / "spools.json").stat().st_uid == run.NOBODY and (folder / "sub" / "history.json").stat().st_uid == run.NOBODY
    assert outside.stat().st_uid == 0                                  # the link's target was not touched


# ---------------------------------------------------------------- the add-on's real start-up sequence


ADDON_SEQUENCE = textwrap.dedent('''
    import json, os, sys
    sys.path.insert(0, sys.argv[1])
    import run                                  # everything is imported while still root, like the add-on's own image
    from ffdash.spools import SpoolStore
    from ffdash.store import DataStore, StorageHealth
    data, prepare = sys.argv[2], sys.argv[3] == "prepare"
    if prepare:
        assert run.prepare_data_dir(data)
    else:
        os.makedirs(data, exist_ok=True)         # root-owned, as Home Assistant provides /data
    run.drop_privileges()
    assert os.geteuid() == run.NOBODY
    health = StorageHealth(True)
    spools = SpoolStore(data, health=health)
    store = DataStore(data, health=health)
    spools.create({"material": "PETG", "initial_g": 1000, "name": "Blue PETG"})
    store.add_print({"file": "x.3mf", "result": "finished", "duration_s": 60})
    store.save_history([{"t": 9999999999, "nozzle": 200}])
    print(json.dumps({"mode": health.mode, "error": health.error}))
''')


def run_as_addon(data: Path, prepare: bool) -> dict:
    out = subprocess.run([sys.executable, "-c", ADDON_SEQUENCE, str(Path(run.__file__).parent), str(data), "prepare" if prepare else "skip"],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.fixture
def addon_root():
    """A world-traversable parent (pytest's own temp dirs are private), standing in for the container's root-owned /data."""
    root = Path(tempfile.mkdtemp(prefix="ffdash-addon-"))
    os.chmod(root, 0o755)
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


@needs_root
def test_data_is_saved_when_the_server_runs_as_nobody_after_the_folder_is_prepared(addon_root):
    data = addon_root / "data" / "ffdash"
    os.chmod(addon_root, 0o755)
    health = run_as_addon(data, prepare=True)
    assert health == {"mode": "disk", "error": None}
    assert {p.name for p in data.iterdir()} >= {"spools.json", "prints.jsonl", "history.json"}
    assert all(p.stat().st_uid == run.NOBODY and stat.S_IMODE(p.stat().st_mode) == 0o600 for p in data.iterdir() if p.is_file())
    again = SpoolStore(data)                                           # "after a restart"
    assert [s["name"] for s in again.view()["spools"]] == ["Blue PETG"]
    assert DataStore(data).prints()["items"][0]["file"] == "x.3mf" and DataStore(data).load_history()


@needs_root
def test_without_preparing_the_folder_the_old_failure_is_reproduced_and_is_now_reported(addon_root):
    data = addon_root / "data"
    data.mkdir(mode=0o755)
    os.chown(data, 0, 0)
    health = run_as_addon(data, prepare=False)                         # what the add-on used to do
    assert health["mode"] == "broken" and "PermissionError" in health["error"]
    assert [p.name for p in data.iterdir()] == []                      # nothing was saved ...
    # ... but it is no longer silent: the state says so, which the page turns into a warning


# ---------------------------------------------------------------- start-up order


def test_main_prepares_the_folder_before_dropping_privileges_and_stays_root_if_it_cannot(tmp_path, monkeypatch):
    import ffdash.__main__ as app_main

    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({"check_code": "12345678", "printer_host": "10.0.0.1", "serial_number": "SNX"}))
    monkeypatch.setattr(run, "OPTIONS", opts)
    monkeypatch.setattr(app_main, "main", lambda: None)
    calls = []
    monkeypatch.setattr(run, "drop_privileges", lambda: calls.append("drop"))
    monkeypatch.setattr(run, "prepare_data_dir", lambda p: calls.append(("prepare", p)) or True)
    monkeypatch.delenv("FF_DATA_DIR", raising=False)
    run.main()
    assert calls == [("prepare", "/data/ffdash"), "drop"]              # prepared first, for the default add-on folder
    calls.clear()
    monkeypatch.setattr(run, "prepare_data_dir", lambda p: calls.append(("prepare", p)) or False)
    run.main()
    assert calls == [("prepare", "/data/ffdash")]                      # could not prepare: do NOT drop privileges (data would be lost)


# ---------------------------------------------------------------- failures are loud


def test_a_data_folder_that_cannot_be_created_degrades_to_memory_and_says_so(tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    bad = str(blocker / "ffdash")
    health = StorageHealth(True)
    store, spools = DataStore(bad, health=health), SpoolStore(bad, health=health)
    assert health.mode == "broken" and "cannot be created" in health.error
    spools.create({"material": "PLA", "initial_g": 500})                # the app keeps working from memory
    store.add_print({"file": "a", "result": "finished"})
    assert len(spools.view()["spools"]) == 1 and health.mode == "broken"
    assert store.prints()["items"][0]["file"] == "a"                      # kept in memory for now (and the page warns it is not saved)


def test_a_failing_save_flips_the_state_and_recovery_flips_it_back(tmp_path, monkeypatch):
    health = StorageHealth(True)
    spools = SpoolStore(tmp_path, health=health)
    spools.create({"material": "PLA", "initial_g": 500})
    assert health.mode == "disk"
    real = os.replace

    def deny(*a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "replace", deny)
    spools.create({"material": "PETG", "initial_g": 500})
    assert health.mode == "broken" and health.error == "the spools could not be saved: PermissionError"
    monkeypatch.setattr(os, "replace", real)
    spools.create({"material": "ABS", "initial_g": 500})
    assert health.mode == "disk" and health.error is None
    assert len(SpoolStore(tmp_path).view()["spools"]) == 3


def test_memory_mode_is_not_an_error():
    h = StorageHealth(False)
    DataStore(None, health=h)
    SpoolStore(None, health=h).create({"material": "PLA", "initial_g": 1})
    assert h.snapshot() == {"mode": "memory", "error": None}


def test_the_page_is_told_about_storage_through_config_and_status(tmp_path):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    s = Settings(mock=True, poll_seconds=60, data_dir=str(blocker / "ffdash"))
    with TestClient(create_app(s, MockBackend(s)), base_url="http://localhost") as c:
        for url in ("/api/config", "/api/status"):
            sto = c.get(url).json()["storage"]
            assert sto["mode"] == "broken" and "cannot be created" in sto["error"]
            assert str(tmp_path) not in json.dumps(sto)                  # no file-system paths in what the browser sees
    ok = Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path / "good"))
    with TestClient(create_app(ok, MockBackend(ok)), base_url="http://localhost") as c:
        assert c.get("/api/config").json()["storage"] == {"mode": "disk", "error": None}
    mem = Settings(mock=True, poll_seconds=60)
    with TestClient(create_app(mem, MockBackend(mem)), base_url="http://localhost") as c:
        assert c.get("/api/status").json()["storage"]["mode"] == "memory"


def test_page_shows_the_storage_warning():
    root = Path(__file__).parent.parent / "ad5x_monitor/ffdash/static"
    js, html = (root / "app.js").read_text(), (root / "index.html").read_text()
    assert 'id="storage-banner"' in html and 'role="alert"' in html and 'id="spool-memory-note"' in html
    assert "renderStorage(st.storage)" in js and 'sto.mode === "broken"' in js


def test_failing_history_and_print_log_saves_are_reported_too(tmp_path, monkeypatch):
    health = StorageHealth(True)
    store = DataStore(tmp_path, health=health)
    store.save_history([{"t": 9999999999, "nozzle": 1}])
    store.add_print({"file": "a", "result": "finished"})
    assert health.mode == "disk"
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
    store.save_history([{"t": 9999999999, "nozzle": 2}])                 # the chart/history save fails ...
    assert health.mode == "broken" and "history.json could not be saved" in health.error
    monkeypatch.setattr(os, "replace", real)
    store.save_history([{"t": 9999999999, "nozzle": 3}])                 # ... and recovers
    assert health.mode == "disk"
    (tmp_path / "prints.jsonl").unlink()
    (tmp_path / "prints.jsonl").mkdir()                                  # make appending to the print log impossible
    store.add_print({"file": "b", "result": "finished"})
    assert health.mode == "broken" and "print log could not be saved" in health.error


def test_failing_drawing_saves_are_reported_too(tmp_path, monkeypatch):
    health = StorageHealth(True)
    store = DataStore(tmp_path, health=health)
    monkeypatch.setattr(os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    store.save_preview("part.3mf", b"gz")
    assert health.mode == "broken" and "could not be saved" in health.error
