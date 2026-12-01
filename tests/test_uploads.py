import asyncio
import time
import io
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ffdash.backend import MockBackend
from ffdash.config import Settings
from ffdash.server import create_app
from ffdash.uploads import UploadError, UploadStore, safe_name

H = {"X-FF-Request": "1"}

SLICE_INFO = """<config><plate>
<metadata key="index" value="1"/><metadata key="prediction" value="5400"/><metadata key="weight" value="21.5"/>
<filament id="1" type="PLA" color="#FF0000" used_m="3.1" used_g="9.0"/>
<filament id="2" type="PLA" color="#0000FF" used_m="4.0" used_g="12.5"/>
<warning msg="bed_temperature_too_high_than_filament" level="1"/>
</plate></config>"""


def make_3mf(plates=1, sliced=True, slice_info=SLICE_INFO) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("3D/3dmodel.model", "<model/>")
        if sliced:
            for i in range(1, plates + 1):
                z.writestr(f"Metadata/plate_{i}.gcode", "; header\nG1 X0 Y0\n")
            z.writestr("Metadata/slice_info.config", slice_info)
    return buf.getvalue()


def client(**kw):
    s = Settings(mock=True, poll_seconds=60, **kw)
    b = MockBackend(s)
    b.state = "ready"
    return TestClient(create_app(s, b), base_url="http://localhost"), b


# ---------------------------------------------------------------- names and store


def test_safe_name():
    assert safe_name("benchy.gcode") == "benchy.gcode"
    assert safe_name("C:\\Users\\me\\My Part (v2).3MF") == "My Part (v2).3MF"
    assert safe_name("../../etc/cron.d/x.gcode") == "x.gcode"
    assert safe_name("we<ird>na;me|.gcode") == "we_ird_na_me_.gcode"
    assert len(safe_name("a" * 400 + ".gcode")) <= 120 and safe_name("a" * 400 + ".gcode").endswith(".gcode")
    for bad in ("", "noext", "script.sh", "x.gcode.exe", ".gcode", "evil.php", "/", "..", "a.3mf/.."):
        with pytest.raises(UploadError):
            safe_name(bad)


async def chunks(data: bytes, n=4096):
    for i in range(0, len(data), n):
        yield data[i:i + n]


def test_idle_store_creates_nothing_on_disk():
    import tempfile

    before = set(Path(tempfile.gettempdir()).glob("ffdash-upload-*"))
    st = UploadStore(max_bytes=1000)
    st.purge(); st.close()
    assert set(Path(tempfile.gettempdir()).glob("ffdash-upload-*")) == before


def test_store_enforces_limits_and_cleans_up(tmp_path):
    async def go():
        st = UploadStore(max_bytes=10_000, max_pending=2, ttl=0.2, root=tmp_path / "up")
        a = await st.receive("a.gcode", chunks(b"G1 X1\n" * 100))
        assert a.path.read_bytes().startswith(b"G1") and a.path.parent.parent == st.root
        with pytest.raises(UploadError) as e:
            await st.receive("big.gcode", chunks(b"x" * 20_000))
        assert e.value.status == 413
        with pytest.raises(UploadError) as e:
            await st.receive("decl.gcode", chunks(b"x"), declared=20_000)
        assert e.value.status == 413
        with pytest.raises(UploadError) as e:
            await st.receive("empty.gcode", chunks(b""))
        assert e.value.status == 400
        assert sorted(p.name for p in st.root.iterdir()) == [a.id]          # failed uploads left nothing behind
        b = await st.receive("b.gcode", chunks(b"G1\n"))
        with pytest.raises(UploadError) as e:
            await st.receive("c.gcode", chunks(b"G1\n"))
        assert e.value.status == 429
        await asyncio.sleep(0.3)                                             # both expire
        assert st.get(a.id) is None and st.get(b.id) is None and list(st.root.iterdir()) == []
        c = await st.receive("c.gcode", chunks(b"G1\n"))
        st.discard("../../etc"); st.discard(c.id)                            # traversal-shaped ids are ignored
        assert list(st.root.iterdir()) == []
        root = st.root
        st.close()
        assert not root.exists()                                             # nothing is left behind

    asyncio.run(go())


# ---------------------------------------------------------------- API


def test_upload_gcode_then_send_and_start():
    c, b = client()
    with c:
        r = c.put("/api/uploads", params={"name": "../evil/part one.gcode"}, content=b"G28\nG1 X5\n", headers=H)
        assert r.status_code == 200
        info = r.json()
        assert info["name"] == "part one.gcode" and info["tools"] == [] and info["size"] == 10
        send = {"start": True, "leveling": False, "confirm": True, "mapping": {"0": 1}}
        assert c.post(f"/api/uploads/{info['id']}/send", json={**send, "confirm": False}, headers=H).status_code == 400
        ok = c.post(f"/api/uploads/{info['id']}/send", json=send, headers=H)
        assert ok.status_code == 200
        call = [x for x in b.calls if x[0] == "upload"][0]
        assert call[1:5] == ("part one.gcode", True, False, {0: 1}) and call[5] == b"G28\nG1 X5\n"[:16]
        assert b.state == "printing" and b.file == "part one.gcode"
        assert c.post(f"/api/uploads/{info['id']}/send", json=send, headers=H).status_code == 404   # staged file is gone after sending


def test_upload_3mf_reports_tools_and_maps_slots():
    c, b = client()
    with c:
        r = c.put("/api/uploads", params={"name": "two_color.3mf"}, content=make_3mf(), headers=H)
        assert r.status_code == 200, r.text
        info = r.json()
        assert [(t["tool_id"], t["color"], t["material"]) for t in info["tools"]] == [(0, "#FF0000", "PLA"), (1, "#0000FF", "PLA")]
        assert info["estimated_time_s"] == 5400 and info["weight_g"] == 21.5 and info["warnings"]
        base = {"start": False, "leveling": True, "confirm": True}
        # slot 4 is empty on the mock printer, so mapping a colour to it is refused and the file stays staged
        assert c.post(f"/api/uploads/{info['id']}/send", json={**base, "mapping": {"0": 1, "1": 4}}, headers=H).status_code == 409
        assert c.post(f"/api/uploads/{info['id']}/send", json={**base, "mapping": {"0": 1}}, headers=H).status_code == 409
        assert c.post(f"/api/uploads/{info['id']}/send", json={**base, "mapping": {"0": 1, "1": 2}}, headers=H).status_code == 200
        assert b.state == "ready"                                      # start=False only stores the file
        assert "two_color.3mf" in [f["name"] for f in c.get("/api/files").json()]


def test_bad_uploads_are_rejected_without_residue():
    c, b = client()
    with c:
        P = "/api/uploads"
        assert c.put(P, params={"name": "x.exe"}, content=b"MZ", headers=H).status_code == 415
        assert c.put(P, params={"name": "x.gcode"}, content=b"", headers=H).status_code == 400
        assert c.put(P, params={"name": "x.3mf"}, content=b"not a zip", headers=H).status_code == 422
        assert "not been sliced" in c.put(P, params={"name": "x.3mf"}, content=make_3mf(sliced=False), headers=H).json()["detail"]
        assert "2 plates" in c.put(P, params={"name": "x.3mf"}, content=make_3mf(plates=2), headers=H).json()["detail"]
        assert c.put(P, params={"name": "x.gcode"}, content=b"G1\n").status_code == 403               # CSRF header missing
        assert not any(call[0] == "upload" for call in b.calls)


def test_upload_size_cap_over_http():
    s = Settings(mock=True, poll_seconds=60, max_upload_mb=1)
    b = MockBackend(s); b.state = "ready"
    with TestClient(create_app(s, b), base_url="http://localhost") as c:
        too_big = b"G1 X1 Y1\n" * 130_000   # ~1.2 MB
        assert c.put("/api/uploads", params={"name": "big.gcode"}, content=too_big, headers=H).status_code == 413
        assert c.put("/api/uploads", params={"name": "ok.gcode"}, content=b"G1\n", headers=H).status_code == 200


def test_upload_guards_busy_read_only_and_discard():
    c, b = client()
    with c:
        info = c.put("/api/uploads", params={"name": "p.gcode"}, content=b"G1\n", headers=H).json()
        b.state = "printing"
        assert c.put("/api/uploads", params={"name": "q.gcode"}, content=b"G1\n", headers=H).status_code == 200      # staging is allowed while printing
        send = {"start": True, "confirm": True, "mapping": {"0": 1}}
        assert c.post(f"/api/uploads/{info['id']}/send", json=send, headers=H).status_code == 409
        assert c.delete(f"/api/uploads/{info['id']}", headers=H).status_code == 200
        assert c.delete(f"/api/uploads/{info['id']}").status_code == 403                            # CSRF header required
        b.state = "ready"
        assert c.post(f"/api/uploads/{info['id']}/send", json=send, headers=H).status_code == 404   # discarded
    ro, b2 = client(read_only=True)
    with ro:
        assert ro.put("/api/uploads", params={"name": "p.gcode"}, content=b"G1\n", headers=H).status_code == 403
        assert b2.calls == []


def test_ad5x_real_backend_builds_slot_mappings_and_other_models_use_plain_upload():
    from ffdash.backend import CommandError, RealBackend

    sent = {}

    class Job:
        async def upload_file_ad5x(self, params):
            sent["ad5x"] = params
            return True

        async def upload_file(self, path, start, leveling):
            sent["plain"] = (path, start, leveling)
            return True

    class Client:
        job_control = Job()

    station = {"slots": [{"id": 1, "name": "PLA", "color": "#111111", "has_filament": True},
                         {"id": 2, "name": "PETG", "color": "", "has_filament": True},
                         {"id": 3, "name": "", "color": "", "has_filament": False}]}
    rb = RealBackend(Settings(check_code="12345678", printer_host="10.0.0.1", serial="SNX"))
    rb._client = Client()
    rb._status = {"caps": {"ad5x": True}, "station": station}
    tools = [{"tool_id": 0, "color": "#FF0000", "material": "PLA"}, {"tool_id": 1, "color": "", "material": "PETG"}]
    assert asyncio.run(rb.upload("/tmp/x/part.3mf", True, False, tools, {0: 1, 1: 2}))
    p = sent["ad5x"]
    assert (p.file_path, p.start_print, p.leveling_before_print) == ("/tmp/x/part.3mf", True, False)
    assert [(m.tool_id, m.slot_id, m.material_name, m.tool_material_color, m.slot_material_color) for m in p.material_mappings] == [
        (0, 1, "PLA", "#FF0000", "#111111"), (1, 2, "PETG", "#FFFFFF", "#FFFFFF")]   # missing colours fall back to white
    with pytest.raises(CommandError):
        asyncio.run(rb.upload("/tmp/x/part.3mf", True, False, tools, {0: 1, 1: 3}))     # slot 3 is empty
    with pytest.raises(CommandError):
        asyncio.run(rb.upload("/tmp/x/part.3mf", True, False, tools, {0: 1}))           # tool 2 unmapped
    rb._status = {"caps": {"ad5x": False}}
    assert asyncio.run(rb.upload("/tmp/x/part.gcode", False, True, [], {})) and sent["plain"] == ("/tmp/x/part.gcode", False, True)
    rb._status = {"caps": {"creator5": True}}
    with pytest.raises(CommandError):
        asyncio.run(rb.upload("/tmp/x/part.gcode", False, True, [], {}))


def test_upload_logs_whether_a_drawing_could_be_built_and_staging_never_touches_the_printer(caplog):
    import logging
    c, b = client()
    with caplog.at_level(logging.INFO, logger="ffdash"), c:
        b.state = "printing"
        info = c.put("/api/uploads", params={"name": "p.gcode"}, content=b"G1 X1 Y1\n", headers=H).json()
        for _ in range(100):
            if any("3D drawing for 'p.gcode'" in r.getMessage() for r in caplog.records):
                break
            time.sleep(0.05)
        assert c.delete(f"/api/uploads/{info['id']}", headers=H).status_code == 200
    assert any("3D drawing for 'p.gcode'" in r.getMessage() for r in caplog.records)
    assert b.calls == []                                                                              # staging only prepares a file
