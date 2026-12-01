"""Experimental deletion of stored files: never claims success without proof, never sends a name it should not."""
import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import CommandError, MockBackend, RealBackend, valid_file_name  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402

ROOT = Path(__file__).parent.parent
H = {"X-FF-Request": "1"}


class FakePrinter:
    """Stands in for the library's client. `works_on` is the command form that really deletes (None: none does)."""

    def __init__(self, names, works_on=None, recent=None, list_fails=False, send_raises=()):
        self.names, self.works_on, self.sent = list(names), works_on, []
        self.recent = list(recent if recent is not None else names)
        self.list_fails, self.send_raises = list_fails, set(send_raises)
        printer = self

        class Tcp:
            async def send_command_async(self, cmd):
                printer.sent.append(cmd)
                if cmd in printer.send_raises:
                    raise OSError("connection reset")
                if printer.works_on and cmd.startswith(printer.works_on):
                    name = cmd[len(printer.works_on):]
                    if name in printer.names:
                        printer.names.remove(name)
                return "CMD M30 Received.\r\nok"                                # the printer says "ok" whatever it did

        class Files:
            async def get_file_list(self):
                if printer.list_fails and printer.sent:
                    raise OSError("list failed")
                return list(printer.names)

            async def get_recent_file_list(self):
                return [SimpleNamespace(gcode_file_name=n, printing_time=60, total_filament_weight=1.0, use_matl_station=False, gcode_tool_datas=[])
                        for n in printer.recent]

        self.tcp_client, self.files = Tcp(), Files()


def backend(printer):
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))
    b._client = printer
    return b


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- the real backend


def test_the_first_form_that_really_deletes_wins_and_later_forms_are_not_tried():
    p = FakePrinter(["a.gcode", "b.3mf"], works_on="~M30 /data/")
    b = backend(p)
    r = run(b.delete_file("a.gcode"))
    assert r == {"deleted": True, "tried": ["~M30 /data/<file>"]}
    assert p.sent == ["~M30 /data/a.gcode"] and p.names == ["b.3mf"]
    assert [f["name"] for f in b.known_files()] == ["b.3mf"]                         # the list the page reads is already updated


def test_a_later_form_is_tried_when_the_first_does_nothing():
    p = FakePrinter(["a.gcode"], works_on="~M30 0:/user/")
    r = run(backend(p).delete_file("a.gcode"))
    assert r["deleted"] is True and p.sent == ["~M30 /data/a.gcode", "~M30 0:/user/a.gcode"]


def test_an_ok_from_the_printer_is_not_proof_when_the_file_is_still_there():
    p = FakePrinter(["a.gcode"], works_on=None)                                       # accepts everything with "ok", deletes nothing
    b = backend(p)
    r = run(b.delete_file("a.gcode"))
    assert r["deleted"] is False and len(r["tried"]) == 2 and p.names == ["a.gcode"]
    assert [f["name"] for f in b.known_files()] == ["a.gcode"] and not b._deleted    # still listed, nothing hidden


def test_a_failed_send_moves_on_and_a_failed_check_is_an_error_not_a_success():
    p = FakePrinter(["a.gcode"], works_on="~M30 0:/user/", send_raises=["~M30 /data/a.gcode"])
    assert run(backend(p).delete_file("a.gcode"))["deleted"] is True                  # the first send blew up, the second worked
    q = FakePrinter(["a.gcode"], works_on="~M30 /data/", list_fails=True)
    b = backend(q)
    with pytest.raises(CommandError):
        run(b.delete_file("a.gcode"))
    assert not b._deleted                                                              # could not verify: nothing is hidden


def test_the_recent_files_list_lagging_behind_does_not_bring_a_deleted_file_back():
    p = FakePrinter(["a.gcode", "b.gcode"], works_on="~M30 /data/", recent=["a.gcode", "b.gcode"])
    b = backend(p)
    run(b.delete_file("a.gcode"))
    p.recent = ["a.gcode", "b.gcode"]                                                  # the printer still lists it as recent
    assert [f["name"] for f in run(b.files())] == ["b.gcode"]
    p.names.append("a.gcode")                                                          # uploaded again later: shown again
    assert [f["name"] for f in run(b.files())] == ["a.gcode", "b.gcode"] and not b._deleted


def test_deleting_the_last_file_empties_the_list():
    p = FakePrinter(["a.gcode"], works_on="~M30 /data/")
    b = backend(p)
    run(b.files())
    run(b.delete_file("a.gcode"))
    assert b.known_files() == []


@pytest.mark.parametrize("name", ["", " ", "a\r\n~M112.gcode", "a\n.gcode", "../x.gcode", "a/b.gcode", "a\\b.gcode", ".", "..", " lead.gcode",
                                  "trail.gcode ", "x" * 256, "tab\t.gcode", "nul\x00.gcode"])
def test_names_that_could_inject_a_command_or_a_path_are_never_sent(name):
    assert valid_file_name(name) is False
    p = FakePrinter([name or "ok.gcode"], works_on="~M30 /data/")                      # even if the printer itself lists it
    with pytest.raises(CommandError):
        run(backend(p).delete_file(name))
    assert p.sent == []


def test_a_name_the_printer_did_not_list_is_never_sent():
    p = FakePrinter(["a.gcode"], works_on="~M30 /data/")
    with pytest.raises(CommandError):
        run(backend(p).delete_file("other.gcode"))
    assert p.sent == []
    for ok in ("Plate3.3mf", "AD5X_Basic_Enclosure_-new_version.4_PLA_10h23m.gcode.3mf", "my model (1).gcode", "ünï.gcode"):
        assert valid_file_name(ok)


def test_without_a_connection_nothing_happens():
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))
    with pytest.raises(CommandError):
        run(b.delete_file("a.gcode"))


# ---------------------------------------------------------------- the web API


def client(delete=True, read_only=False):
    s = Settings(mock=True, poll_seconds=60, experimental_delete=delete, read_only=read_only)
    b = MockBackend(s)
    b.state = "ready"
    return TestClient(create_app(s, b), base_url="http://localhost"), b


def names(c):
    return [f["name"] for f in c.get("/api/files").json()]


def test_deleting_is_off_unless_the_option_is_on():
    c, b = client(delete=False)
    with c:
        r = c.post("/api/files/delete", json={"name": "benchy_4color.gcode", "confirm": True}, headers=H)
        assert r.status_code == 403 and "benchy_4color.gcode" in names(c) and b.calls == []
        assert c.get("/api/config").json()["delete_files"] is False


def test_a_confirmed_delete_removes_the_file_and_reports_it():
    c, b = client()
    with c:
        assert c.get("/api/config").json()["delete_files"] is True
        r = c.post("/api/files/delete", json={"name": "benchy_4color.gcode", "confirm": True}, headers=H)
        assert r.status_code == 200 and r.json()["deleted"] is True
        assert "benchy_4color.gcode" not in names(c) and b.calls == [("delete_file", "benchy_4color.gcode")]


def test_a_printer_that_does_not_delete_is_reported_honestly():
    c, b = client()
    b.delete_works = False
    with c:
        r = c.post("/api/files/delete", json={"name": "benchy_4color.gcode", "confirm": True}, headers=H)
        assert r.status_code == 200 and r.json()["deleted"] is False and len(r.json()["tried"]) == 2
        assert "benchy_4color.gcode" in names(c)


def test_the_guards_confirm_csrf_busy_unknown_names_and_read_only():
    c, b = client()
    body = {"name": "benchy_4color.gcode", "confirm": True}
    with c:
        assert c.post("/api/files/delete", json=body).status_code == 403                                       # CSRF header required
        assert c.post("/api/files/delete", json={"name": "benchy_4color.gcode"}, headers=H).status_code == 400    # confirm required
        assert c.post("/api/files/delete", json={"name": "benchy_4color.gcode", "confirm": False}, headers=H).status_code == 400
        for bad in ({"name": ""}, {"name": "x" * 300}, {}, {"name": 5}, {"confirm": True}):
            assert c.post("/api/files/delete", json={**{"confirm": True}, **bad}, headers=H).status_code == 422
        assert c.post("/api/files/delete", json={"name": "nope.gcode", "confirm": True}, headers=H).status_code == 409
        assert c.post("/api/files/delete", json={"name": "a\r\nb.gcode", "confirm": True}, headers=H).status_code == 409
        for busy in ("printing", "paused", "heating"):
            b.state = busy
            assert c.post("/api/files/delete", json=body, headers=H).status_code == 409, busy
        assert b.calls == [] and "benchy_4color.gcode" in names(c)
    ro, rb = client(read_only=True)
    with ro:
        assert ro.post("/api/files/delete", json=body, headers=H).status_code == 403
        assert ro.get("/api/config").json()["delete_files"] is False and rb.calls == []


def test_option_manifest_and_page_wiring():
    cfg = yaml.safe_load((ROOT / "ad5x_monitor/config.yaml").read_text(encoding="utf-8"))
    assert cfg["options"]["experimental_delete"] is False and cfg["schema"]["experimental_delete"] == "bool"      # off by default
    assert set(cfg["options"]) == set(cfg["schema"])
    tr = yaml.safe_load((ROOT / "ad5x_monitor/translations/en.yaml").read_text(encoding="utf-8"))
    assert set(tr["configuration"]) == set(cfg["options"])
    run_mod = importlib.import_module("run")
    assert run_mod.env_from_options({"check_code": "12345678"})["FF_EXPERIMENTAL_DELETE"] == "0"
    assert run_mod.env_from_options({"check_code": "12345678", "experimental_delete": True})["FF_EXPERIMENTAL_DELETE"] == "1"
    assert Settings.from_env({"FF_MOCK": "1", "FF_EXPERIMENTAL_DELETE": "1"}).experimental_delete is True
    assert Settings.from_env({"FF_MOCK": "1"}).experimental_delete is False
    js = (ROOT / "ad5x_monitor/ffdash/static/app.js").read_text(encoding="utf-8")
    for needle in ("deleteFileFlow", "api/files/delete", "state.cfg.delete_files", "confirm: true", "only says", "Delete it on the printer's screen"):
        assert needle in js, needle
