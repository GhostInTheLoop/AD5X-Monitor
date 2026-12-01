"""Findings of the security review: what a visitor who is not logged in learns, session logout, request sizes, resource limits."""
import builtins
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import COOKIE, MAX_BODY, LoginLimiter, create_app, make_token, token_parts, valid_token  # noqa: E402
from ffdash.store import DataStore  # noqa: E402

ROOT = Path(__file__).parent.parent
H = {"X-FF-Request": "1"}
PW = "correct-horse-battery"


def secured(**kw):
    s = Settings(mock=True, poll_seconds=60, bind="0.0.0.0", password=PW, slicer_url="http://internal-nas.lan:3001", kwh_price=0.3, printer_watts=120, **kw)
    return TestClient(create_app(s, MockBackend(s)), base_url="http://localhost"), s


def login(c):
    r = c.post("/api/login", json={"password": PW}, headers=H)
    assert r.status_code == 200
    return r


# ---------------------------------------------------------------- what a stranger can learn


def test_before_logging_in_only_the_login_screens_needs_are_sent():
    c, _ = secured()
    with c:
        anon = c.get("/api/config").json()
        assert anon == {"auth_required": True, "authenticated": False}                      # nothing about the network, prices or limits
        for secret in ("internal-nas", "slicer_url", "energy", "limits", "presets", "currency", "storage", "delete_files"):
            assert secret not in str(anon)
        login(c)
        full = c.get("/api/config").json()
        assert full["authenticated"] is True and full["slicer_url"] == "http://internal-nas.lan:3001" and full["limits"] and full["energy"]["watts"] == 120


def test_without_a_password_the_config_is_unchanged_and_a_wrong_or_forged_session_is_a_stranger():
    s = Settings(mock=True, poll_seconds=60)
    with TestClient(create_app(s, MockBackend(s)), base_url="http://localhost") as c:
        cfg = c.get("/api/config").json()
        assert cfg["authenticated"] is True and cfg["limits"] and cfg["auth_required"] is False
    c, _ = secured()
    with c:
        c.cookies.set(COOKIE, "9999999999.0123456789abcdef." + "0" * 64)
        assert c.get("/api/config").json() == {"auth_required": True, "authenticated": False}
        assert c.get("/api/status").status_code == 401


def test_the_page_asks_for_the_full_config_after_logging_in():
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    start = js[js.index("async function start()"):]
    assert 'state.cfg = await api("api/config")' in start[: start.index("\n}\n")]            # start() fetches it itself, after authentication
    boot = js[js.index("// ------------------------------------------------------------ boot"):]
    assert "const first = await api(\"api/config\")" in boot and "state.cfg = await api(\"api/config\")" not in boot


# ---------------------------------------------------------------- sessions


def test_tokens_are_distinct_and_any_change_to_them_is_refused():
    _, s = secured()
    a, b = make_token(s), make_token(s)
    assert a != b and valid_token(s, a) and valid_token(s, b)
    exp, nonce, sig = a.split(".")
    for bad in (f"{int(exp) + 1}.{nonce}.{sig}", f"{exp}.{'0' * 16}.{sig}", f"{exp}.{nonce}.{'0' * 64}", f"{exp}.{nonce}", f"{exp}.{nonce}.{sig}.x",
                f"{exp}.{nonce.upper()}.{sig}", f"{exp}.zzzzzzzzzzzzzzzz.{sig}", "", None, "x" * 5000, f"{exp}.{nonce}.{sig}" + "0" * 300):
        assert not valid_token(s, bad), bad
    assert not valid_token(s, a, now=time.time() + s.session_ttl + 5)                            # expired
    assert token_parts(s, a)[1] == nonce
    assert not valid_token(s, a, revoked={nonce}) and valid_token(s, a, revoked={"other"})
    other = Settings(mock=True, session_secret="a-different-secret")
    assert not valid_token(other, a)                                                             # signed with another secret


def test_logging_out_really_ends_that_session_and_only_that_one():
    c, _ = secured()
    with c:
        login(c)
        stolen = c.cookies.get(COOKIE)
        assert c.get("/api/status").status_code == 200
        other = TestClient(c.app, base_url="http://localhost")
        with other:
            login(other)                                                                          # a second, separate session
            assert c.post("/api/logout", headers=H).status_code == 200
            assert c.get("/api/status").status_code == 401
            thief = TestClient(c.app, base_url="http://localhost")
            with thief:
                thief.cookies.set(COOKIE, stolen)                                                 # the old cookie, replayed
                assert thief.get("/api/status").status_code == 401
                assert thief.get("/api/config").json()["authenticated"] is False
            assert other.get("/api/status").status_code == 200                                    # the other session is unaffected


def test_the_login_limiter_cannot_grow_without_bound_and_still_limits():
    lim = LoginLimiter(limit=3, window=60)
    for i in range(5000):
        lim.record_failure(f"10.0.{i // 250}.{i % 250}")
    assert len(lim.fails) <= LoginLimiter.MAX_KEYS
    for _ in range(3):
        lim.record_failure("attacker")
    assert lim.blocked("attacker") and not lim.blocked("someone-else")
    old = LoginLimiter(limit=3, window=60)
    old.fails = {f"k{i}": [time.time() - 3600] for i in range(1500)}                              # stale entries are forgotten first
    old.record_failure("new")
    assert len(old.fails) < 1500 and "new" in old.fails


# ---------------------------------------------------------------- request sizes


def test_a_big_body_is_refused_before_it_is_read_except_for_file_uploads():
    c, _ = secured()
    with c:
        login(c)
        big = b'{"pad": "' + b"x" * (MAX_BODY + 10) + b'"}'
        ct = {**H, "content-type": "application/json"}
        for method, path in (("post", "/api/maintenance/tasks"), ("put", "/api/maintenance/hours"), ("post", "/api/preheat"), ("delete", "/api/prints")):
            r = c.request(method.upper(), path, content=big, headers=ct)
            assert r.status_code == 413, (method, path)
        assert c.post("/api/maintenance/tasks", json={"name": "ok", "every_h": 10}, headers=H).status_code == 200      # normal requests are fine
        assert c.get("/api/maintenance").status_code == 200

        def chunks():                                                                           # what Home Assistant's ingress sends: no declared length
            yield b'{"name": "x",'
            yield b'"every_h": 5}'
        r = c.post("/api/maintenance/tasks", content=chunks(), headers=ct)
        assert r.status_code == 200 and r.json()["name"] == "x"                                  # a small body of unknown length is accepted
        up = c.put("/api/uploads", params={"name": "big.gcode"}, content=b"G1 X1\n" * 900_000, headers=H)   # ~5.4 MB: an upload may be large
        assert up.status_code == 200


def test_a_big_body_is_refused_even_without_logging_in():
    c, _ = secured()
    with c:
        r = c.post("/api/login", content=b'{"password": "' + b"x" * (MAX_BODY + 10) + b'"}', headers={**H, "content-type": "application/json"})
        assert r.status_code == 413


# ---------------------------------------------------------------- files are closed


def test_the_print_log_closes_the_files_it_opens(tmp_path, monkeypatch):
    opened = []
    real_open = builtins.open

    class Tracked:
        def __init__(self, fh):
            self.fh, self.closed_flag = fh, False

        def __getattr__(self, name):
            return getattr(self.fh, name)

        def __enter__(self):
            self.fh.__enter__()
            return self

        def __exit__(self, *a):
            self.closed_flag = True
            return self.fh.__exit__(*a)

        def __iter__(self):
            return iter(self.fh)

        def close(self):
            self.closed_flag = True
            self.fh.close()

    def tracking_open(file, *args, **kwargs):
        fh = real_open(file, *args, **kwargs)
        if str(file).endswith("prints.jsonl"):
            t = Tracked(fh)
            opened.append(t)
            return t
        return fh

    store = DataStore(tmp_path, max_prints=5)
    monkeypatch.setattr(builtins, "open", tracking_open)
    for i in range(12):
        store.add_print({"ended": 1_800_000_000 + i, "file": f"f{i}", "result": "finished"})
    assert len(store.prints()["items"]) > 0
    assert opened and all(t.closed_flag for t in opened)                                         # every handle was closed by us, not left to the garbage collector
