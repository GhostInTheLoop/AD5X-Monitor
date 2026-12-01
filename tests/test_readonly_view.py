"""The optional read-only copy of the panel (for a wall display): password protected and unable to control anything."""
import asyncio
import importlib
import inspect
import socket
import sys
from pathlib import Path

import httpx
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

import ffdash.__main__ as entry  # noqa: E402
from ffdash.backend import MockBackend  # noqa: E402
from ffdash.config import ConfigError, Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402

ROOT = Path(__file__).parent.parent
H = {"X-FF-Request": "1"}
PASSWORD = "wall-display-pw"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- settings


def test_the_read_only_view_is_off_by_default_and_needs_a_real_password():
    assert Settings(mock=True).ro_port == 0
    Settings(mock=True, ro_port=8788, ro_password=PASSWORD).validate()
    for bad_pw in ("", "short", "x" * 129, "has\nnewline-in-it", "tab\there-12345"):
        with pytest.raises(ConfigError):
            Settings(mock=True, ro_port=8788, ro_password=bad_pw).validate()
    for bad_port in (80, 1023, 65536, 8787):                                      # privileged, out of range, or the main port
        with pytest.raises(ConfigError):
            Settings(mock=True, ro_port=bad_port, ro_password=PASSWORD).validate()
    Settings(mock=True, ro_port=0, ro_password="").validate()                      # off: nothing to check
    assert PASSWORD not in repr(Settings(mock=True, ro_port=8788, ro_password=PASSWORD))
    s = Settings.from_env({"FF_MOCK": "1", "FF_RO_PORT": "8788", "FF_RO_PASSWORD": PASSWORD})
    assert (s.ro_port, s.ro_password) == (8788, PASSWORD)
    with pytest.raises(ConfigError):
        Settings.from_env({"FF_MOCK": "1", "FF_RO_PORT": "8788"})                  # enabled without a password


def test_the_copy_can_control_nothing_and_has_its_own_login():
    main = Settings(mock=True, ro_port=8788, ro_password=PASSWORD, read_only=False, ingress=True, bind="127.0.0.1", slicer_dir="/share/x",
                    experimental_delete=True, allowed_hosts=("a.example",), password=None)
    ro = entry.read_only_settings(main)
    assert ro.read_only is True and ro.ingress is False and ro.bind == "0.0.0.0" and ro.port == 8788
    assert ro.password == PASSWORD and ro.auth_required is True
    assert ro.ro_port == 0 and ro.ro_password == "" and ro.slicer_dir == "" and ro.experimental_delete is False and ro.allowed_hosts == ()
    assert ro.session_secret != main.session_secret
    ro.validate()


def test_the_add_on_options_and_manifest():
    cfg = yaml.safe_load((ROOT / "ad5x_monitor/config.yaml").read_text(encoding="utf-8"))
    assert cfg["options"]["readonly_view"] is False and cfg["options"]["readonly_view_password"] == ""             # off by default
    assert cfg["schema"]["readonly_view"] == "bool" and cfg["schema"]["readonly_view_password"] == "password?"
    assert cfg["ports"] == {"8788/tcp": None}                                                                        # offered, but not published until chosen
    assert "8788/tcp" in cfg["ports_description"] and set(cfg["options"]) == set(cfg["schema"])
    tr = yaml.safe_load((ROOT / "ad5x_monitor/translations/en.yaml").read_text(encoding="utf-8"))
    assert set(tr["configuration"]) == set(cfg["options"]) and "8788/tcp" in tr["network"]
    run = importlib.import_module("run")
    assert run.env_from_options({"check_code": "12345678"})["FF_RO_PORT"] == "0"
    on = run.env_from_options({"check_code": "12345678", "readonly_view": True, "readonly_view_password": PASSWORD})
    assert (on["FF_RO_PORT"], on["FF_RO_PASSWORD"]) == ("8788", PASSWORD)


# ---------------------------------------------------------------- nothing can be changed through it


def test_every_route_that_changes_something_checks_the_read_only_switch():
    s = Settings(mock=True, read_only=True)
    app = create_app(s, MockBackend(s))
    unguarded = []
    for r in app.routes:
        if (getattr(r, "methods", None) or set()) & {"POST", "PUT", "DELETE", "PATCH"} and "need_control(" not in inspect.getsource(r.endpoint):
            unguarded.append(r.path)
    assert sorted(unguarded) == ["/api/login", "/api/logout"]                                 # only the login itself is open


# ---------------------------------------------------------------- the two servers together


class Counting(MockBackend):
    def __init__(self, settings):
        super().__init__(settings)
        self.starts = self.stops = 0

    async def start(self):
        self.starts += 1
        await super().start()

    async def stop(self):
        self.stops += 1
        await super().stop()


def test_both_servers_run_share_one_backend_and_stop_together():
    main_port, ro_port = free_port(), free_port()
    settings = Settings(mock=True, poll_seconds=60, bind="127.0.0.1", port=main_port, ro_port=ro_port, ro_password=PASSWORD)
    backend = Counting(settings)
    backend.state = "ready"

    async def go():
        main, follower = entry.build_servers(settings, backend)
        run = asyncio.create_task(entry.run_servers(main, follower))
        for _ in range(100):
            if main.started and follower.started:
                break
            await asyncio.sleep(0.05)
        assert main.started and follower.started
        out = {}
        async with httpx.AsyncClient(timeout=10) as c:
            main_url, ro_url = f"http://127.0.0.1:{main_port}", f"http://127.0.0.1:{ro_port}"
            out["main_status"] = (await c.get(main_url + "/api/status")).status_code
            out["ro_anonymous"] = (await c.get(ro_url + "/api/status")).status_code                       # login required
            out["ro_bad_login"] = (await c.post(ro_url + "/api/login", json={"password": "wrong-password"}, headers=H)).status_code
            login = await c.post(ro_url + "/api/login", json={"password": PASSWORD}, headers=H)
            out["ro_login"] = login.status_code
            out["ro_status"] = (await c.get(ro_url + "/api/status")).json()["state"]
            out["ro_config"] = (await c.get(ro_url + "/api/config")).json()
            body = {"preset": "PLA"}
            out["ro_control"] = (await c.post(ro_url + "/api/preheat", json=body, headers=H)).status_code     # logged in, still refused
            out["ro_cancel"] = (await c.post(ro_url + "/api/job/cancel", json={"confirm": True}, headers=H)).status_code
            out["ro_other_host"] = (await c.get(ro_url + "/api/status", headers={"Host": "wall.example.test"})).status_code
            out["main_control"] = (await c.post(main_url + "/api/preheat", json=body, headers=H)).status_code
        main.should_exit = True
        await asyncio.wait_for(run, 15)
        out["follower_stopped"] = follower.should_exit
        out["closed"] = []
        for port in (main_port, ro_port):
            with socket.socket() as s:
                out["closed"].append(s.connect_ex(("127.0.0.1", port)) != 0)
        return out

    out = asyncio.run(go())
    assert out["main_status"] == 200 and out["ro_anonymous"] == 401 and out["ro_bad_login"] in (401, 403) and out["ro_login"] == 200
    assert out["ro_status"] == "ready" and out["ro_config"]["read_only"] is True and out["ro_config"]["delete_files"] is False
    assert out["ro_control"] == 403 and out["ro_cancel"] == 403                                          # nothing can be controlled
    assert out["ro_other_host"] == 200                                                                    # reachable by the address you use
    assert out["main_control"] == 200                                                                    # the main panel is unaffected
    assert out["follower_stopped"] and out["closed"] == [True, True]
    assert (backend.starts, backend.stops) == (1, 1)                                                      # one printer connection, started and stopped once


def test_without_the_option_only_one_server_is_built():
    s = Settings(mock=True, poll_seconds=60, port=free_port())
    main, follower = entry.build_servers(s, MockBackend(s))
    assert follower is None and main.config.port == s.port
