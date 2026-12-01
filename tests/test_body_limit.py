"""Request bodies: capped in size, but never refused just because their length was not declared (Home Assistant's ingress does that)."""
import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.limits import BodyLimit  # noqa: E402
from ffdash.server import MAX_BODY, create_app  # noqa: E402

H = {"X-FF-Request": "1", "content-type": "application/json"}


# ---------------------------------------------------------------- the middleware by itself


def drive(method, path, headers, chunks, limit=100):
    """Run BodyLimit around a recording app. Returns (response status or None, body the app saw or None, sent messages)."""
    seen = {}

    async def app(scope, receive, send):
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        seen["body"] = body
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    sent = []

    async def send(msg):
        sent.append(msg)

    pending = list(chunks)

    async def receive():
        if pending:
            body, more = pending.pop(0)
            return {"type": "http.request", "body": body, "more_body": more}
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": method, "path": path, "headers": [(k.encode().lower(), v.encode()) for k, v in headers.items()]}
    asyncio.run(BodyLimit(app, limit)(scope, receive, send))
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return status, seen.get("body"), sent


def test_a_body_of_unknown_length_that_fits_reaches_the_app_unchanged():
    status, body, _ = drive("POST", "/api/x", {}, [(b"hello ", True), (b"wor", True), (b"ld", False)])
    assert status == 200 and body == b"hello world"
    status, body, _ = drive("DELETE", "/api/x", {}, [(b"", False)])                                    # an empty body, no length declared
    assert status == 200 and body == b""


def test_a_body_of_unknown_length_over_the_limit_is_refused_and_the_app_never_runs():
    status, body, sent = drive("POST", "/api/x", {}, [(b"x" * 60, True), (b"y" * 60, False)])
    assert status == 413 and body is None
    assert json.loads(sent[-1]["body"]) == {"detail": "Request body too large"}
    status, body, _ = drive("POST", "/api/x", {}, [(b"x" * 10, True)] * 30 + [(b"", False)])          # many small pieces add up
    assert status == 413 and body is None
    assert drive("POST", "/api/x", {}, [(b"x" * 100, False)])[0] == 200                              # exactly the limit is fine
    assert drive("POST", "/api/x", {}, [(b"x" * 101, False)])[0] == 413


def test_a_declared_length_over_the_limit_or_nonsense_is_refused_without_reading():
    for bad in ("101", "99999999999", "abc", "-5", "1.5", ""):
        status, body, _ = drive("POST", "/api/x", {"Content-Length": bad}, [(b"x", False)])
        assert status == 413 and body is None, bad
    status, body, _ = drive("POST", "/api/x", {"Content-Length": "5"}, [(b"hello", False)])
    assert status == 200 and body == b"hello"


def test_requests_that_are_not_limited_pass_straight_through():
    big = [(b"x" * 500, False)]
    for method, path in (("GET", "/api/status"), ("HEAD", "/api/x"), ("PUT", "/api/uploads"), ("POST", "/index.html"), ("POST", "/apix")):
        status, body, _ = drive(method, path, {}, big)
        assert status == 200 and body == b"x" * 500, (method, path)
    assert drive("PUT", "/api/uploads/other", {}, big)[0] == 413                                     # only the upload itself is exempt
    assert drive("PATCH", "/api/x", {}, big)[0] == 413


def test_a_client_that_goes_away_is_not_an_error():
    status, body, sent = drive("POST", "/api/x", {}, [(b"partial", True)])                           # then a disconnect
    assert status is None and body is None and sent == []


# ---------------------------------------------------------------- through the real app, the way Home Assistant sends it


def chunked(data: bytes, piece=7):
    for i in range(0, len(data), piece):
        yield data[i:i + piece]


def app_client(**kw):
    s = Settings(mock=True, poll_seconds=60, **kw)
    b = MockBackend(s)
    b.state = "ready"
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def test_every_kind_of_change_works_when_the_body_has_no_declared_length():
    c, b = app_client()
    with c:
        r = c.post("/api/maintenance/tasks", content=chunked(json.dumps({"name": "Check belts", "every_h": 90}).encode()), headers=H)
        assert r.status_code == 200 and r.json()["every_h"] == 90.0
        tid = r.json()["id"]
        assert c.put(f"/api/maintenance/tasks/{tid}", content=chunked(b'{"every_h": 40}'), headers=H).status_code == 200
        assert c.post("/api/preheat", content=chunked(b'{"preset": "PLA"}'), headers=H).status_code == 200
        assert c.post(f"/api/maintenance/tasks/{tid}/done", content=chunked(b"{}"), headers=H).status_code == 200
        assert c.request("DELETE", f"/api/maintenance/tasks/{tid}", content=iter([]), headers=H).status_code == 200             # a DELETE with an empty chunked body
        assert c.post("/api/spools", content=chunked(b'{"material": "PLA", "initial_g": 1000, "price": 20}'), headers=H).status_code == 200
        up = c.put("/api/uploads", params={"name": "a.gcode"}, content=chunked(b"G1 X1 Y1\n" * 50, 64), headers={"X-FF-Request": "1"})
        assert up.status_code == 200                                                                              # and an upload
        assert c.request("DELETE", f"/api/uploads/{up.json()['id']}", content=iter([]), headers={"X-FF-Request": "1"}).status_code == 200
        names = [f["name"] for f in c.get("/api/files").json()]
        assert c.post("/api/job/pause", content=iter([]), headers=H).status_code in (200, 409)                       # reaches the handler (state-dependent answer)
        assert names


def test_an_oversize_body_with_no_declared_length_is_refused_and_nothing_happens():
    c, b = app_client()
    with c:
        before = c.get("/api/maintenance").json()
        big = b'{"name": "x", "every_h": 5, "pad": "' + b"x" * (MAX_BODY + 10) + b'"}'
        r = c.post("/api/maintenance/tasks", content=chunked(big, 65536), headers=H)
        assert r.status_code == 413
        assert c.get("/api/maintenance").json() == before                                                         # the app never saw it
        r = c.request("DELETE", "/api/prints", content=chunked(b"x" * (MAX_BODY + 10), 65536), headers=H)
        assert r.status_code == 413


def test_the_login_still_works_chunked_and_an_oversize_one_is_refused_before_authentication():
    c, _ = app_client(bind="0.0.0.0", password="correct-horse-battery")
    with c:
        r = c.post("/api/login", content=chunked(b'{"password": "correct-horse-battery"}'), headers=H)
        assert r.status_code == 200
        assert c.get("/api/status").status_code == 200
    c2, _ = app_client(bind="0.0.0.0", password="correct-horse-battery")
    with c2:
        r = c2.post("/api/login", content=chunked(b'{"password": "' + b"x" * (MAX_BODY + 10) + b'"}', 65536), headers=H)
        assert r.status_code == 413


def test_in_home_assistants_ingress_mode_with_the_proxys_chunked_requests():
    s = Settings(mock=True, poll_seconds=60, ingress=True, ingress_peer="172.30.32.2", bind="0.0.0.0")
    b = MockBackend(s)
    b.state = "ready"
    app = create_app(s, b)
    proxy = {**H, "Origin": "http://192.168.9.3:8123", "X-Forwarded-Host": "192.168.9.3:8123"}             # as the browser and the proxy send them
    with TestClient(app, base_url="http://172.30.32.1:8787", client=("172.30.32.2", 50000)) as c:
        assert c.get("/api/status").status_code == 200
        r = c.post("/api/maintenance/tasks", content=chunked(b'{"name": "Via ingress", "every_h": 25}'), headers=proxy)
        assert r.status_code == 200
        assert c.request("DELETE", f"/api/maintenance/tasks/{r.json()['id']}", content=iter([]), headers=proxy).status_code == 200
        assert c.post("/api/spools", content=chunked(b'{"material": "PETG", "initial_g": 1000}'), headers=proxy).status_code == 200
        up = c.put("/api/uploads", params={"name": "ingress.gcode"}, content=chunked(b"G1 X1\n" * 200, 100), headers={"X-FF-Request": "1", "Origin": "http://192.168.9.3:8123", "X-Forwarded-Host": "192.168.9.3:8123"})
        assert up.status_code == 200
        big = c.post("/api/maintenance/tasks", content=chunked(b"x" * (MAX_BODY + 10), 65536), headers=proxy)
        assert big.status_code == 413
    with TestClient(app, base_url="http://172.30.32.1:8787", client=("10.0.0.9", 50000)) as stranger:         # anything but the proxy is still refused
        assert stranger.post("/api/maintenance/tasks", content=chunked(b'{"name": "x", "every_h": 5}'), headers=proxy).status_code == 403
