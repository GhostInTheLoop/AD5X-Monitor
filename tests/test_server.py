import json
import time

import pytest
from fastapi.testclient import TestClient

from ffdash.backend import MockBackend
from ffdash.config import ConfigError, Settings
from ffdash.server import create_app, make_token, valid_token

H = {"X-FF-Request": "1"}


def client(**kw):
    s = Settings(mock=True, poll_seconds=60, **kw)
    backend = MockBackend(s)
    return TestClient(create_app(s, backend), base_url="http://localhost"), backend, s


def test_status_never_leaks_identifiers():
    s = Settings(mock=True, serial="SNSECRET123", check_code="87654321", printer_host="10.9.8.7")
    with TestClient(create_app(s, MockBackend(s)), base_url="http://localhost") as c:
        body = c.get("/api/status").text + c.get("/api/config").text + c.get("/api/files").text
    for secret in ("SNSECRET123", "87654321", "10.9.8.7"):
        assert secret not in body


def test_real_sanitizer_has_no_identifier_fields():
    from flashforge.models import FFMachineInfo
    from ffdash.backend import RealBackend

    info = FFMachineInfo(ip_address="10.9.8.7", mac_address="AA:BB:CC:DD:EE:FF",
                         flash_cloud_register_code="FLASHCODE", polar_cloud_register_code="POLARCODE", name="x")
    out = json.dumps(RealBackend._sanitize(info))
    for secret in ("10.9.8.7", "AA:BB:CC:DD:EE:FF", "FLASHCODE", "POLARCODE"):
        assert secret not in out


def test_post_requires_custom_header_and_matching_origin():
    c, _, _ = client()
    with c:
        assert c.post("/api/led", json={"on": False}).status_code == 403
        assert c.post("/api/led", json={"on": False}, headers={**H, "Origin": "http://evil.example"}).status_code == 403
        assert c.post("/api/led", json={"on": False}, headers={**H, "Origin": "http://localhost"}).status_code == 200


def test_host_header_rejected_on_loopback_bind():
    c, _, _ = client()
    with c:
        assert c.get("/api/status", headers={"Host": "attacker.example"}).status_code == 400
        assert c.get("/api/status").status_code == 200


def test_auth_flow_and_lockout():
    c, _, s = client(password="correct-horse")
    with c:
        assert c.get("/api/status").status_code == 401
        assert c.get("/api/config").json()["authenticated"] is False
        for _ in range(5):
            assert c.post("/api/login", json={"password": "nope"}, headers=H).status_code == 401
        assert c.post("/api/login", json={"password": "correct-horse"}, headers=H).status_code == 429
    c2, _, _ = client(password="correct-horse")
    with c2:
        r = c2.post("/api/login", json={"password": "correct-horse"}, headers=H)
        assert r.status_code == 200
        assert "httponly" in r.headers["set-cookie"].lower() and "samesite=strict" in r.headers["set-cookie"].lower()
        assert c2.get("/api/status").status_code == 200


def test_token_expiry_and_tamper():
    s = Settings(mock=True, password="correct-horse")
    t = make_token(s)
    assert valid_token(s, t)
    assert not valid_token(s, t[:-1] + ("0" if t[-1] != "0" else "1"))
    assert not valid_token(s, t, now=time.time() + s.session_ttl + 5)
    assert not valid_token(s, None) and not valid_token(s, "garbage")


def test_refuses_open_network_bind_without_password():
    with pytest.raises(ConfigError):
        Settings(mock=True, bind="0.0.0.0").validate()
    Settings(mock=True, bind="0.0.0.0", password="longenough").validate()
    with pytest.raises(ConfigError):
        Settings(mock=True, password="short").validate()
    with pytest.raises(ConfigError):
        Settings.from_env({})  # real mode needs host/serial/check code


def test_cancel_requires_confirm():
    c, b, _ = client()
    with c:
        assert c.post("/api/job/cancel", json={}, headers=H).status_code == 400
        assert ("cancel",) not in b.calls
        assert c.post("/api/job/cancel", json={"confirm": True}, headers=H).status_code == 200
        assert ("cancel",) in b.calls


def test_read_only_blocks_every_control():
    c, b, _ = client(read_only=True)
    with c:
        for path, body in [("/api/job/pause", {}), ("/api/job/cancel", {"confirm": True}), ("/api/led", {"on": True}),
                           ("/api/speed", {"percent": 100}), ("/api/temp", {"target": "bed", "value": 50}),
                           ("/api/print", {"file": "calibration_cube.gcode", "confirm": True})]:
            assert c.post(path, json=body, headers=H).status_code == 403, path
        assert b.calls == []
        assert c.get("/api/status").status_code == 200


def test_limits_enforced():
    c, b, _ = client()
    with c:
        assert c.post("/api/temp", json={"target": "nozzle", "value": 281}, headers=H).status_code == 422
        assert c.post("/api/temp", json={"target": "bed", "value": 111}, headers=H).status_code == 422
        assert c.post("/api/temp", json={"target": "bed", "value": -1}, headers=H).status_code == 422
        assert c.post("/api/temp", json={"target": "chamber", "value": 5}, headers=H).status_code == 422
        assert c.post("/api/speed", json={"percent": 400}, headers=H).status_code == 422
        assert b.calls == []
        assert c.post("/api/temp", json={"target": "nozzle", "value": 200}, headers=H).status_code == 200


def test_print_guards():
    c, b, _ = client()
    with c:
        # busy
        assert c.post("/api/print", json={"file": "calibration_cube.gcode", "confirm": True}, headers=H).status_code == 409
        b.state = "ready"
        assert c.post("/api/print", json={"file": "calibration_cube.gcode"}, headers=H).status_code == 400  # no confirm
        assert c.post("/api/print", json={"file": "../../etc/passwd", "confirm": True}, headers=H).status_code == 404
        assert c.post("/api/print", json={"file": "benchy_4color.gcode", "confirm": True, "mapping": {"0": 4, "1": 2}}, headers=H).status_code == 409  # empty slot
        assert c.post("/api/print", json={"file": "benchy_4color.gcode", "confirm": True, "mapping": {"9": 1}}, headers=H).status_code == 422
        assert c.post("/api/print", json={"file": "benchy_4color.gcode", "confirm": True, "mapping": {"0": 1, "1": 2}}, headers=H).status_code == 200
        assert b.state == "printing"


def test_thumbnail_only_for_listed_files():
    c, _, _ = client()
    with c:
        assert c.get("/api/files/thumb", params={"name": "not-listed.gcode"}).status_code == 404
        r = c.get("/api/files/thumb", params={"name": "calibration_cube.gcode"})
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert r.headers["x-content-type-options"] == "nosniff"


def test_security_headers_and_no_docs():
    c, _, _ = client()
    with c:
        r = c.get("/")
        assert "script-src 'self'" in r.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert c.get("/docs").status_code == 404 or "swagger" not in c.get("/docs").text.lower()
        assert c.get("/openapi.json").status_code == 404 or "paths" not in c.get("/openapi.json").text


def test_camera_absent_returns_404():
    c, _, _ = client()
    with c:
        assert c.get("/api/camera").status_code == 404


def test_camera_url_only_points_at_printer():
    from ffdash.backend import RealBackend

    s = Settings(printer_host="192.168.1.50", serial="x", check_code="y")
    rb = RealBackend(s)

    class I:  # minimal stand-in
        camera_stream_url = "http://169.254.169.254/latest/meta-data"
    assert rb._camera_url(I()) == "http://192.168.1.50:8080/?action=stream"
    I.camera_stream_url = "http://192.168.1.50:8080/?action=stream"
    assert rb._camera_url(I()) == I.camera_stream_url
    I.camera_stream_url = ""
    assert rb._camera_url(I()) == ""


# ---------------------------------------------------------------- Home Assistant add-on (ingress)


def ingress_client(peer="testclient"):
    s = Settings(mock=True, poll_seconds=60, ingress=True, ingress_peer=peer, bind="0.0.0.0")
    s.validate()  # must not demand a password in ingress mode
    return TestClient(create_app(s, MockBackend(s)), base_url="http://172.30.33.5:8787"), s


def test_ingress_rejects_any_peer_but_ha_proxy():
    c, _ = ingress_client(peer="172.30.32.2")  # the test client is not that address
    with c:
        assert c.get("/api/status").status_code == 403
        assert c.post("/api/job/pause", headers=H).status_code == 403
        assert c.get("/").status_code == 403


def test_ingress_accepts_proxy_and_checks_origin_against_forwarded_host():
    c, _ = ingress_client()
    with c:
        assert c.get("/api/status").status_code == 200
        ha = {**H, "Origin": "http://homeassistant.local:8123", "X-Forwarded-Host": "homeassistant.local:8123"}
        assert c.post("/api/led", json={"on": False}, headers=ha).status_code == 200
        evil = {**H, "Origin": "http://evil.example", "X-Forwarded-Host": "homeassistant.local:8123"}
        assert c.post("/api/led", json={"on": False}, headers=evil).status_code == 403
        assert c.post("/api/led", json={"on": False}, headers={"Origin": "http://homeassistant.local:8123"}).status_code == 403


def test_non_ingress_ignores_forwarded_host():
    c, _, _ = client()
    with c:
        spoof = {**H, "Origin": "http://evil.example", "X-Forwarded-Host": "evil.example"}
        assert c.post("/api/led", json={"on": False}, headers=spoof).status_code == 403


def test_addon_options_map_to_settings(tmp_path):
    import run

    env = run.env_from_options({"printer_host": " 192.168.1.50 ", "serial_number": "SN1", "check_code": "12345678",
                                "read_only": True, "poll_seconds": 7, "max_nozzle": 260, "max_bed": 100})
    s = Settings.from_env(env)
    assert (s.printer_host, s.serial, s.check_code, s.read_only, s.poll_seconds) == ("192.168.1.50", "SN1", "12345678", True, 7)
    assert s.ingress and s.bind == "0.0.0.0" and s.max_nozzle == 260 and s.password is None
    with pytest.raises(ConfigError):  # no check code gives a clear startup error
        Settings.from_env(run.env_from_options({"printer_host": "", "serial_number": "", "check_code": ""}))
    s2 = Settings.from_env(run.env_from_options({"check_code": "12345678", "scan_network": "192.168.1.0/24"}))
    assert s2.printer_host == "" and s2.serial == "" and s2.scan_network == "192.168.1.0/24"


def test_frontend_uses_relative_urls_only():
    import re
    from pathlib import Path

    js = (Path(__file__).parent.parent / "ad5x_monitor/ffdash/static/app.js").read_text()
    assert not re.findall(r"""["'`]/api/""", js), "absolute /api URLs break under ingress"
    html = (Path(__file__).parent.parent / "ad5x_monitor/ffdash/static/index.html").read_text()
    assert not re.findall(r"""(?:src|href)=["']/""", html)


def test_only_ingress_mode_may_be_framed_and_only_by_same_origin():
    ing, _ = ingress_client()
    with ing:
        csp = ing.get("/").headers["content-security-policy"]
        assert "frame-ancestors 'self'" in csp and "frame-ancestors 'none'" not in csp
        assert "script-src 'self'" in csp and "default-src 'none'" in csp  # everything else stays strict
    c, _, _ = client()
    with c:
        assert "frame-ancestors 'none'" in c.get("/").headers["content-security-policy"]
