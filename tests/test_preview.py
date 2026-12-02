import gzip
import io
import json
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from ffdash.backend import MockBackend, _png
from ffdash.config import Settings
from ffdash.server import create_app
from ffdash.store import DataStore, PREVIEWS_KEPT, preview_key
from test_toolpath import cube

H = {"X-FF-Request": "1"}
PNG = _png(8, 8, (10, 20, 30), (200, 100, 50))

SLICE_INFO = """<config><plate>
<metadata key="index" value="1"/><metadata key="prediction" value="3600"/><metadata key="weight" value="10"/>
<filament id="1" type="PLA" color="#111111" used_g="5"/><filament id="2" type="PLA" color="#EEEEEE" used_g="5"/>
</plate></config>"""


def make_3mf(layers=4, with_png=True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("3D/3dmodel.model", "<model/>")
        z.writestr("Metadata/plate_1.gcode", cube(layers=layers, tool_at=2))
        z.writestr("Metadata/slice_info.config", SLICE_INFO)
        if with_png:
            z.writestr("Metadata/plate_1.png", PNG)
    return buf.getvalue()


def client(tmp_path=None):
    s = Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path) if tmp_path else "")
    b = MockBackend(s)
    b.state = "ready"
    return TestClient(create_app(s, b), base_url="http://localhost"), b, s


def wait_for_model(c, name, tries=40):
    for _ in range(tries):
        r = c.get("/api/model", params={"file": name})
        if r.status_code == 200:
            return r
        time.sleep(0.05)
    return r


def test_3mf_preview_picture_is_offered_in_the_upload_dialog():
    c, b, _ = client()
    with c:
        info = c.put("/api/uploads", params={"name": "two.3mf"}, content=make_3mf(), headers=H).json()
        assert info["has_preview"] is True
        pic = c.get(f"/api/uploads/{info['id']}/preview")
        assert pic.status_code == 200 and pic.headers["content-type"] == "image/png" and pic.content.startswith(b"\x89PNG")
        assert pic.headers["x-content-type-options"] == "nosniff"
        plain = c.put("/api/uploads", params={"name": "a.gcode"}, content=cube(layers=2).encode(), headers=H).json()
        assert not plain.get("has_preview") and c.get(f"/api/uploads/{plain['id']}/preview").status_code == 404
        assert c.get("/api/uploads/nope1234/preview").status_code == 404
        assert c.get("/api/uploads/x/preview").status_code == 404
        no_png = c.put("/api/uploads", params={"name": "b.3mf"}, content=make_3mf(with_png=False), headers=H).json()
        assert no_png["has_preview"] is False


def test_sending_saves_a_drawing_in_the_loaded_filament_colours_and_the_job_reports_its_layers():
    c, b, _ = client()
    with c:
        info = c.put("/api/uploads", params={"name": "two.3mf"}, content=make_3mf(layers=4), headers=H).json()
        ok = c.post(f"/api/uploads/{info['id']}/send", json={"start": True, "leveling": True, "confirm": True, "mapping": {"0": 1, "1": 3}}, headers=H)
        assert ok.status_code == 200
        r = c.get("/api/model", params={"file": "two.3mf"})
        assert r.status_code == 200 and r.headers["content-encoding"] == "gzip"
        data = r.json()
        assert data["layer_count"] == 4 and data["layer_step"] == 1 and len(data["layers"]) == 4
        assert data["tools"] == {"0": "#E5483D", "1": "#F2C230"}          # slot 1 and slot 3 of the mock printer, not the 3MF's colours
        st = c.get("/api/status").json()
        assert st["file"] == "two.3mf" and st["total_layers"] == 4


def test_no_drawing_when_the_send_fails_or_the_file_is_discarded():
    c, b, _ = client()
    with c:
        a = c.put("/api/uploads", params={"name": "failing.3mf"}, content=make_3mf(), headers=H).json()
        bad = c.post(f"/api/uploads/{a['id']}/send", json={"start": True, "confirm": True, "mapping": {"0": 1, "1": 4}}, headers=H)   # slot 4 is empty
        assert bad.status_code == 409 and c.get("/api/model", params={"file": "failing.3mf"}).status_code == 404
        d = c.put("/api/uploads", params={"name": "dropped.3mf"}, content=make_3mf(), headers=H).json()
        assert c.delete(f"/api/uploads/{d['id']}", headers=H).status_code == 200
        assert c.get("/api/model", params={"file": "dropped.3mf"}).status_code == 404


def test_model_endpoint_validation_and_safe_names():
    c, b, _ = client()
    with c:
        assert c.get("/api/model").status_code == 422
        assert c.get("/api/model", params={"file": "x" * 301}).status_code == 422
        for name in ("../../etc/passwd", "..\\..\\x", "unknown.3mf", ""):
            assert c.get("/api/model", params={"file": name}).status_code in (404, 422)


def test_drawing_survives_a_restart_and_is_not_served_without_login(tmp_path):
    c, b, s = client(tmp_path)
    with c:
        info = c.put("/api/uploads", params={"name": "keep me.3mf"}, content=make_3mf(layers=3), headers=H).json()
        c.post(f"/api/uploads/{info['id']}/send", json={"start": False, "confirm": True, "mapping": {"0": 1, "1": 2}}, headers=H)
        assert wait_for_model(c, "keep me.3mf").status_code == 200
    again = TestClient(create_app(Settings(mock=True, poll_seconds=60, data_dir=str(tmp_path)), MockBackend(Settings(mock=True, data_dir=str(tmp_path)))), base_url="http://localhost")
    with again:
        assert again.get("/api/model", params={"file": "keep me.3mf"}).json()["layer_count"] == 3
    locked = TestClient(create_app(Settings(mock=True, poll_seconds=60, password="correct-horse", data_dir=str(tmp_path)),
                                   MockBackend(Settings(mock=True, data_dir=str(tmp_path)))), base_url="http://localhost")
    with locked:
        assert locked.get("/api/model", params={"file": "keep me.3mf"}).status_code == 401


# ---------------------------------------------------------------- store


def test_preview_keys_are_filesystem_safe():
    for raw in ("../../etc/passwd", "a/b\\c.3mf", "..", "", "x" * 500, "naïve name.3mf"):
        key = preview_key(raw)
        assert "/" not in key and "\\" not in key and key not in ("", ".", "..") and len(key) <= 120


def test_store_keeps_only_the_most_recent_previews(tmp_path):
    s = DataStore(tmp_path)
    for i in range(PREVIEWS_KEPT + 6):
        s.save_preview(f"file{i}.3mf", gzip.compress(json.dumps({"i": i}).encode()))
        time.sleep(0.01)
    kept = sorted((tmp_path / "previews").glob("*.json.gz"))
    assert len(kept) == PREVIEWS_KEPT
    assert s.load_preview("file0.3mf") is None and s.load_preview(f"file{PREVIEWS_KEPT + 5}.3mf") is not None
    assert oct((tmp_path / "previews" / f"file{PREVIEWS_KEPT + 5}.3mf.json.gz").stat().st_mode & 0o777) == "0o600"
    m = DataStore(None)
    for i in range(9):
        m.save_preview(f"m{i}", b"x")
    assert m.load_preview("m0") is None and m.load_preview("m8") == b"x"


def test_status_flags_when_a_drawing_exists_for_the_current_job():
    c, b, _ = client()
    with c:
        assert c.get("/api/status").json()["has_model"] is False
        info = c.put("/api/uploads", params={"name": "two.3mf"}, content=make_3mf(), headers=H).json()
        assert c.post(f"/api/uploads/{info['id']}/send", json={"start": True, "confirm": True, "mapping": {"0": 1, "1": 2}}, headers=H).status_code == 200
        assert c.get("/api/status").json()["has_model"] is True
        b.file = "something_else.gcode"
        assert c.get("/api/status").json()["has_model"] is False


def test_page_wiring_for_the_preview():
    from pathlib import Path

    root = Path(__file__).parent.parent / "ad5x_monitor/ffdash/static"
    js, html, css = (root / "app.js").read_text(), (root / "index.html").read_text(), (root / "style.css").read_text()
    for needle in ('id="model"', 'id="thumb-mask"', 'id="view-switch"', 'data-view="3d"', 'data-view="top"', 'data-view="thumb"'):
        assert needle in html, needle
    assert "api/model?file=" in js and "api/uploads/${info.id}/preview" in js and "modelUsable" in js
    assert "Math.abs(d.layer_count - st.total_layers)" in js          # a drawing is only trusted if its layer count matches the printer's
    for sink in (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert sink not in js, sink                                   # printer/file-supplied text is never inserted as HTML
    assert ".thumb-mask" in css and ".view-switch" in css


def test_the_hidden_attribute_always_wins_over_display_rules():
    """`.view-switch`/`.job-media` set `display:`, which silently defeats `hidden` unless this rule exists."""
    from pathlib import Path

    css = (Path(__file__).parent.parent / "ad5x_monitor/ffdash/static/style.css").read_text()
    assert "[hidden] { display: none !important; }" in css


def test_sending_logs_whether_a_drawing_was_saved(caplog):
    import logging
    c, b, _ = client()
    with caplog.at_level(logging.INFO, logger="ffdash"), c:
        info = c.put("/api/uploads", params={"name": "two.3mf"}, content=make_3mf(), headers=H).json()
        assert c.post(f"/api/uploads/{info['id']}/send", json={"start": True, "confirm": True, "mapping": {"0": 1, "1": 2}}, headers=H).status_code == 200
    assert any("Saved the 3D drawing for 'two.3mf'" in r.getMessage() for r in caplog.records)


def test_the_hint_explains_a_layer_count_mismatch():
    js = (Path(__file__).parent.parent / "ad5x_monitor/ffdash/static/app.js").read_text()
    assert "the printer reports" in js and "so it is not shown" in js


def test_a_slow_drawing_is_still_saved_after_the_send_returns(monkeypatch, tmp_path):
    import ffdash.server as server_mod
    import ffdash.uploads as uploads_mod

    real = uploads_mod.build_preview

    def slow(path, colors):
        time.sleep(0.8)                                   # stands for a huge file on a slow host
        return real(path, colors)

    monkeypatch.setattr(uploads_mod, "build_preview", slow)
    monkeypatch.setattr(server_mod, "DRAWING_WAIT_S", 0.05)
    import tempfile
    (tmp_path / "t").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "t"))      # keep this test's temporary files apart from any other
    (tmp_path / "data").mkdir()
    c, b, _ = client(tmp_path / "data")
    with c:
        info = c.put("/api/uploads", params={"name": "big.gcode"}, content=cube(layers=3).encode(), headers=H).json()
        t0 = time.time()
        assert c.post(f"/api/uploads/{info['id']}/send", json={"start": True, "confirm": True, "mapping": {"0": 1}}, headers=H).status_code == 200
        assert time.time() - t0 < 0.6                                                   # the send did not wait for it
        assert c.get("/api/model", params={"file": "big.gcode"}).status_code == 404     # not ready yet...
        r = wait_for_model(c, "big.gcode", tries=100)
        assert r.status_code == 200                                                     # ...but saved once it finishes, files were kept for it
        for _ in range(100):                                                            # and the temporary copy is then removed
            leftovers = [p for p in (tmp_path / "t").glob("ffdash-upload-*/*") if p.is_dir()]
            if not leftovers:
                break
            time.sleep(0.05)
        assert not leftovers


def test_a_discard_before_sending_still_cancels_the_drawing(monkeypatch):
    import ffdash.uploads as uploads_mod
    started = []

    def slow(path, colors):
        started.append(1)
        time.sleep(0.3)
        return None

    monkeypatch.setattr(uploads_mod, "build_preview", slow)
    c, b, _ = client()
    with c:
        info = c.put("/api/uploads", params={"name": "a.gcode"}, content=cube(layers=2).encode(), headers=H).json()
        assert c.delete(f"/api/uploads/{info['id']}", headers=H).status_code == 200
        assert c.post(f"/api/uploads/{info['id']}/send", json={"start": True, "confirm": True, "mapping": {"0": 1}}, headers=H).status_code == 404


def test_the_drawing_can_be_attached_to_the_job_that_is_already_printing():
    c, b, _ = client()
    with c:
        info = c.put("/api/uploads", params={"name": "two.3mf"}, content=make_3mf(), headers=H).json()
        attach = lambda **kw: c.post(f"/api/uploads/{info['id']}/attach-drawing", json=kw.pop("json", {"mapping": {"0": 1}}), headers=kw.pop("headers", H))
        b.state, b.file = "ready", "two.3mf"
        assert attach().status_code == 409                                  # nothing is printing
        b.state, b.file = "printing", "other.3mf"
        assert attach().status_code == 409                                  # a different file is printing
        b.file = "two.3mf"
        assert attach(headers={}).status_code == 403                        # CSRF header required
        assert attach(json={"mapping": {"9": 1}}).status_code == 422
        assert attach(json={"mapping": {"0": 9}}).status_code == 422
        assert c.get("/api/status").json()["has_model"] is False
        r = attach()
        assert r.status_code == 200 and r.json() == {"ok": True, "ready": True}
        assert c.get("/api/status").json()["has_model"] is True            # the Job card can now offer the 3D view
        assert wait_for_model(c, "two.3mf").status_code == 200
        assert b.calls == [] or all(call[0] != "upload" for call in b.calls)   # nothing was sent to the printer
        assert c.post(f"/api/uploads/{info['id']}/attach-drawing", json={"mapping": {}}, headers=H).status_code == 404   # the upload was released
    s = Settings(mock=True, poll_seconds=60, data_dir="", read_only=True)
    ro = TestClient(create_app(s, MockBackend(s)), base_url="http://localhost")
    with ro:
        assert ro.post("/api/uploads/zzzzzzzzzz/attach-drawing", json={}, headers=H).status_code == 403     # read-only mode


def test_the_dialog_offers_the_running_file_a_3d_view_instead_of_sending():
    js = (Path(__file__).parent.parent / "ad5x_monitor/ffdash/static/app.js").read_text()
    assert "attach-drawing" in js and "forRunning" in js and "Nothing will be sent" in js


def test_the_upload_reports_whether_its_drawing_is_ready(monkeypatch):
    import ffdash.uploads as uploads_mod

    real = uploads_mod.build_preview
    monkeypatch.setattr(uploads_mod, "build_preview", lambda path, colors: (time.sleep(0.5), real(path, colors))[1])
    c, b, _ = client()
    with c:
        info = c.put("/api/uploads", params={"name": "a.gcode"}, content=cube(layers=2).encode(), headers=H).json()
        assert c.get(f"/api/uploads/{info['id']}/drawing").json() == {"state": "building"}
        for _ in range(100):
            state = c.get(f"/api/uploads/{info['id']}/drawing").json()["state"]
            if state != "building":
                break
            time.sleep(0.05)
        assert state == "ready"
        assert c.get("/api/uploads/zzzzzzzzzz/drawing").status_code == 404
        monkeypatch.setattr(uploads_mod, "build_preview", lambda path, colors: None)
        bad = c.put("/api/uploads", params={"name": "b.gcode"}, content=b"G1 X1\n", headers=H).json()
        for _ in range(100):
            state = c.get(f"/api/uploads/{bad['id']}/drawing").json()["state"]
            if state != "building":
                break
            time.sleep(0.05)
        assert state == "failed"


def test_the_dialog_keeps_the_save_button_off_until_the_drawing_is_ready():
    js = (Path(__file__).parent.parent / "ad5x_monitor/ffdash/static/app.js").read_text()
    assert "watchDrawing" in js and "button.disabled = true" in js and 'd.state === "ready"' in js and "yes.disabled = false" in js


def test_the_job_card_shows_start_and_estimated_end_times():
    root = Path(__file__).parent.parent / "ad5x_monitor/ffdash/static"
    js, html = (root / "app.js").read_text(), (root / "index.html").read_text()
    assert 'id="s-start" class="sub"' in html and 'id="s-end" class="sub"' in html     # small lines under Elapsed and Remaining
    assert html.index('id="s-remaining"') < html.index('id="s-end"') < html.index('id="s-elapsed"') < html.index('id="s-start"')        # the end under Remaining, the start under Elapsed
    assert "`Started ${fmtClock(jt.start)}`" in js and "`Ends about ${fmtClock(jt.end)}${usual != null ?" in js
    assert "function jobTimes" in js and "const fmtClock" in js
    assert "now - st.elapsed_s" in js and "now + st.remaining_s" in js           # start = now - elapsed, end = now + remaining
    assert "keep.file !== st.file" in js                                          # a new job restarts the estimate
