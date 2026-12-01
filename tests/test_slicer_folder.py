import asyncio
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import run
from ffdash.backend import MockBackend
from ffdash.config import ConfigError, Settings
from ffdash.server import create_app
from ffdash.slicer import CHUNK, SlicerFolder
from ffdash.uploads import UploadError
from test_preview import make_3mf as make_3mf_png

H = {"X-FF-Request": "1"}
MB = 1024 * 1024


def folder(tmp_path, max_mb=250):
    d = tmp_path / "exports"
    d.mkdir()
    return d, SlicerFolder(str(d), max_mb * MB)


def put(d: Path, name: str, data=b"G1 X1 Y1\n", mtime=None):
    p = d / name
    p.write_bytes(data)
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


def run_async(coro):
    return asyncio.run(coro)


async def read_all(gen):
    return b"".join([c async for c in gen])


# ---------------------------------------------------------------- what is offered


def test_only_plain_allowed_files_are_listed_newest_first(tmp_path):
    d, f = folder(tmp_path)
    put(d, "old.gcode", mtime=1000)
    put(d, "new.3MF", mtime=3000)                                  # extension check is case-insensitive
    put(d, "mid.gx", mtime=2000)
    put(d, "notes.txt"); put(d, "script.sh"); put(d, "archive.zip"); put(d, "noext")
    put(d, ".hidden.gcode"); put(d, "empty.gcode", data=b"")
    (d / "folder.3mf").mkdir()                                     # a directory with an allowed-looking name
    (d / "sub").mkdir(); put(d / "sub", "nested.gcode")           # not recursed into
    outside = tmp_path / "outside.gcode"
    outside.write_text("secret")
    os.symlink(outside, d / "link-to-file.gcode")                  # links are never offered, even to a real file
    os.symlink(d / "old.gcode", d / "link-inside.gcode")
    os.symlink(tmp_path, d / "link-to-dir.3mf")
    assert [x["name"] for x in f.list()] == ["new.3MF", "mid.gx", "old.gcode"]
    assert set(f.list()[0]) == {"name", "size", "mtime"}            # nothing about where the folder is


def test_size_limits_and_unreadable_files(tmp_path, monkeypatch):
    d, f = folder(tmp_path, max_mb=1)
    put(d, "ok.gcode", data=b"x" * 1000)
    put(d, "huge.gcode", data=b"x" * (MB + 1))
    assert [x["name"] for x in f.list()] == ["ok.gcode"]
    real = os.access
    monkeypatch.setattr(os, "access", lambda p, m: False if str(p).endswith("ok.gcode") else real(p, m))
    assert f.list() == []                                          # a file we cannot read is not offered


def test_disabled_missing_and_empty_folders(tmp_path):
    off = SlicerFolder("", MB)
    assert (off.enabled, off.available(), off.list()) == (False, False, [])
    gone = SlicerFolder(str(tmp_path / "nope"), MB)
    assert (gone.enabled, gone.available(), gone.list()) == (True, False, [])
    d, f = folder(tmp_path)
    assert (f.enabled, f.available(), f.list()) == (True, True, [])


def test_listing_is_capped(tmp_path):
    from ffdash.slicer import MAX_LISTED

    d, f = folder(tmp_path)
    for i in range(MAX_LISTED + 25):
        put(d, f"f{i:04d}.gcode", mtime=1000 + i)
    listed = f.list()
    assert len(listed) == MAX_LISTED and listed[0]["name"] == f"f{MAX_LISTED + 24:04d}.gcode"


# ---------------------------------------------------------------- reading a file


def test_only_names_the_folder_offers_can_be_read(tmp_path):
    d, f = folder(tmp_path)
    put(d, "a.gcode", data=b"A" * (CHUNK * 2 + 17))
    assert run_async(read_all(f.chunks("a.gcode"))) == b"A" * (CHUNK * 2 + 17)       # several chunks, byte for byte
    secret = tmp_path / "secret.gcode"
    secret.write_text("secret")
    for bad in ("../secret.gcode", "sub/../a.gcode", "/etc/passwd", str(secret), "..", ".", "", "a.gcode/", "a.gcode\x00.txt", "missing.gcode", "A.GCODE"):
        with pytest.raises(UploadError) as e:
            run_async(read_all(f.chunks(bad)))
        assert e.value.status == 404, bad


def test_a_file_swapped_for_a_link_after_listing_is_not_followed(tmp_path, monkeypatch):
    d, f = folder(tmp_path)
    p = put(d, "a.gcode")
    secret = tmp_path / "secret.gcode"
    secret.write_text("TOP SECRET")
    monkeypatch.setattr(f, "size_of", lambda name: 5)                # the listing check passed ...
    p.unlink()
    os.symlink(secret, p)                                            # ... and then the file became a link
    with pytest.raises(UploadError) as e:
        run_async(read_all(f.chunks("a.gcode")))
    assert e.value.status == 404


def test_a_file_that_grows_after_listing_is_refused_on_the_open_handle(tmp_path, monkeypatch):
    d, f = folder(tmp_path, max_mb=1)
    put(d, "a.gcode", data=b"x" * (MB + 10))
    monkeypatch.setattr(f, "size_of", lambda name: 100)
    with pytest.raises(UploadError) as e:
        run_async(read_all(f.chunks("a.gcode")))
    assert e.value.status == 422


# ---------------------------------------------------------------- through the API


def client(tmp_path, slicer_dir, **kw):
    s = Settings(mock=True, poll_seconds=60, slicer_dir=str(slicer_dir) if slicer_dir else "", **kw)
    b = MockBackend(s)
    b.state = "ready"
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_listing_api(tmp_path):
    d, _ = folder(tmp_path)
    put(d, "part.3mf", data=make_3mf_png())
    c, b = client(tmp_path, d)
    with c:
        body = c.get("/api/slicer-files").json()
        assert body["enabled"] and body["available"] and [x["name"] for x in body["files"]] == ["part.3mf"]
        assert str(tmp_path) not in c.get("/api/slicer-files").text            # no server paths leak
    off, _ = client(tmp_path, None)
    with off:
        assert off.get("/api/slicer-files").json() == {"enabled": False, "available": False, "files": []}
    locked = TestClient(create_app(Settings(mock=True, password="correct-horse", slicer_dir=str(d)), MockBackend(Settings(mock=True))), base_url="http://localhost")
    with locked:
        assert locked.get("/api/slicer-files").status_code == 401


def test_a_slicer_file_goes_through_the_normal_review_and_send_and_is_left_untouched(tmp_path):
    d, _ = folder(tmp_path)
    original = make_3mf_png(layers=3)
    src = put(d, "My Part (v2).3mf", data=original)
    c, b = client(tmp_path, d)
    with c:
        r = c.post("/api/slicer-files/stage", json={"name": "My Part (v2).3mf"}, headers=H)
        assert r.status_code == 200, r.text
        info = r.json()
        assert info["name"] == "My Part (v2).3mf" and info["has_preview"] and [t["tool_id"] for t in info["tools"]] == [0, 1]   # same review as an upload
        assert c.get(f"/api/uploads/{info['id']}/preview").status_code == 200
        ok = c.post(f"/api/uploads/{info['id']}/send", json={"start": True, "leveling": True, "confirm": True, "mapping": {"0": 1, "1": 2}}, headers=H)
        assert ok.status_code == 200 and b.state == "printing" and b.file == "My Part (v2).3mf"
    assert src.read_bytes() == original and src.exists()                          # the shared folder is only ever read


def test_staging_guards(tmp_path):
    d, _ = folder(tmp_path)
    put(d, "a.gcode"); put(d, "weird<name>.gcode")
    outside = tmp_path / "outside.gcode"; outside.write_text("secret")
    os.symlink(outside, d / "link.gcode")
    c, b = client(tmp_path, d)
    with c:
        stage = lambda name, **kw: c.post("/api/slicer-files/stage", json={"name": name}, **{"headers": H, **kw})
        assert stage("a.gcode", headers={}).status_code == 403                      # CSRF header
        for bad in ("link.gcode", "../outside.gcode", "missing.gcode", "/etc/passwd", "sub/a.gcode"):
            assert stage(bad).status_code == 404, bad
        assert c.post("/api/slicer-files/stage", json={}, headers=H).status_code == 422
        assert c.post("/api/slicer-files/stage", json={"name": "x" * 256}, headers=H).status_code == 422
        r = stage("weird<name>.gcode")
        assert r.status_code == 200 and r.json()["name"] == "weird_name_.gcode"      # the printer-side name is cleaned
        b.state = "printing"
        assert stage("a.gcode").status_code == 200                                   # staging is allowed while printing; sending is not (see test_uploads)
    ro, rb = client(tmp_path, d, read_only=True)
    with ro:
        assert ro.post("/api/slicer-files/stage", json={"name": "a.gcode"}, headers=H).status_code == 403


def test_staged_slicer_files_obey_the_same_limits_as_uploads(tmp_path):
    d, _ = folder(tmp_path)
    for i in range(4):
        put(d, f"p{i}.gcode")
    c, b = client(tmp_path, d)
    with c:
        codes = [c.post("/api/slicer-files/stage", json={"name": f"p{i}.gcode"}, headers=H).status_code for i in range(4)]
        assert codes == [200, 200, 200, 429]                                        # at most 3 pending, like uploads
    put(d, "bad.3mf", data=b"not a zip")
    c2, _ = client(tmp_path, d)
    with c2:
        assert c2.post("/api/slicer-files/stage", json={"name": "bad.3mf"}, headers=H).status_code == 422     # same 3MF validation


# ---------------------------------------------------------------- configuration and wiring


def test_settings_and_add_on_options():
    assert run.env_from_options({"check_code": "12345678"})["FF_SLICER_DIR"] == "/share/orcaslicer"
    assert run.env_from_options({"check_code": "12345678", "slicer_folder": ""})["FF_SLICER_DIR"] == ""
    assert run.env_from_options({"check_code": "12345678", "slicer_folder": " /share/x "})["FF_SLICER_DIR"] == "/share/x"
    Settings(check_code="12345678", slicer_dir="/share/orcaslicer").validate()
    for bad in ("share/relative", "../x", "relative"):
        with pytest.raises(ConfigError):
            Settings(check_code="12345678", slicer_dir=bad).validate()


def test_manifest_mounts_share_read_only_and_page_is_wired():
    import yaml

    root = Path(__file__).parent.parent / "ad5x_monitor"
    cfg = yaml.safe_load((root / "config.yaml").read_text())
    assert {"type": "share", "read_only": True} in cfg["map"]                       # the add-on cannot modify the shared folder
    assert set(cfg["options"]) == set(cfg["schema"]) and cfg["options"]["slicer_folder"] == "/share/orcaslicer"
    js, html = (root / "ffdash/static/app.js").read_text(), (root / "ffdash/static/index.html").read_text()
    assert 'id="slicer-box"' in html and 'id="slicer-files"' in html
    assert "api/slicer-files/stage" in js and "sendFlow(info)" in js and "loadSlicerFiles" in js
    for sink in (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert sink not in js, sink


# ---------------------------------------------------------------- the "Open OrcaSlicer" link


def test_slicer_url_is_validated_and_offered_to_the_page(tmp_path):
    ok = ["https://homeassistant.local:3001", "http://192.168.1.20:3001/", "https://ha.example.org/slicer"]
    for url in ok:
        Settings(check_code="12345678", slicer_url=url).validate()
    for bad in ("javascript:alert(1)", "data:text/html,x", "file:///etc/passwd", "ftp://x/y", "//host/x", "host:3001", "https://", "https://u:p@host/",
                "https://ho st/", "https://host/" + "a" * 300):
        with pytest.raises(ConfigError):
            Settings(check_code="12345678", slicer_url=bad).validate()
    assert run.env_from_options({"check_code": "12345678", "slicer_url": " https://ha.local:3001 "})["FF_SLICER_URL"] == "https://ha.local:3001"
    c, _ = client(tmp_path, None, slicer_url="https://ha.local:3001")
    with c:
        assert c.get("/api/config").json()["slicer_url"] == "https://ha.local:3001"
    root = Path(__file__).parent.parent / "ad5x_monitor/ffdash/static"
    js, html = (root / "app.js").read_text(), (root / "index.html").read_text()
    assert 'id="slicer-open"' in html and 'rel="noopener noreferrer"' in html and 'target="_blank"' in html
    assert "safeUrl(state.cfg.slicer_url" in js                          # shown as a link only if it also passes the page's own scheme check
