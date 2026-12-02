"""When the printer refuses a command, the message carries the printer's own reason (the printer library logs it)."""
import asyncio
import logging
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent / "ad5x_monitor"))

from ffdash.backend import MockBackend, RealBackend  # noqa: E402
from ffdash.config import Settings  # noqa: E402
from ffdash.server import create_app  # noqa: E402

H = {"X-FF-Request": "1"}
LIB = logging.getLogger("flashforge.api.controls.job_control")


@pytest.fixture
def backend():
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50", serial="SNX123456"))
    b.serial = "SNX123456"
    root = logging.getLogger("flashforge")
    root.addHandler(b._lib_warnings)
    old = root.level
    root.setLevel(logging.DEBUG)
    yield b
    root.removeHandler(b._lib_warnings)
    root.setLevel(old)


# ---------------------------------------------------------------- remembering the library's reason


def test_the_last_recent_warning_is_reported(backend):
    assert backend.last_printer_message() == ""                                                  # nothing yet
    LIB.info("AD5X upload response status: %s", 200)                                              # only warnings count
    assert backend.last_printer_message() == ""
    LIB.warning("AD5X upload failed: printer response code=%s, message=%s", 2, "Printer is Busy")
    assert backend.last_printer_message() == "AD5X upload failed: printer response code=2, message=Printer is Busy"
    LIB.warning("a newer one")
    assert backend.last_printer_message() == "a newer one"


def test_an_old_warning_is_not_blamed_for_a_new_refusal(backend):
    LIB.warning("something from long ago")
    backend._lib_warnings.last = (backend._lib_warnings.last[0], time.monotonic() - 60)
    assert backend.last_printer_message() == ""
    assert backend.last_printer_message(max_age=120) == "something from long ago"


def test_secrets_are_removed_and_the_text_is_tidied_and_bounded(backend):
    LIB.warning("request to 192.168.1.50 with check code 12345678 for printer SNX123456 failed")
    msg = backend.last_printer_message()
    assert "12345678" not in msg and "SNX123456" not in msg and msg.count("<redacted>") == 2
    LIB.warning("line one\nline two\r\n\ttabbed   spaced")
    assert backend.last_printer_message() == "line one line two tabbed spaced"
    LIB.warning("x" * 1000)
    assert len(backend.last_printer_message()) == 200


def test_a_broken_log_record_never_disturbs_anything(backend):
    class Bad:
        def getMessage(self):
            raise ValueError("boom")
    backend._lib_warnings.emit(Bad())
    assert backend.last_printer_message() == ""


def test_the_handler_is_attached_while_running_and_removed_on_stop(backend):
    root = logging.getLogger("flashforge")
    root.removeHandler(backend._lib_warnings)
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50"))

    async def idle():
        await asyncio.sleep(0)
    b._run = idle

    async def go():
        await b.start()
        attached = b._lib_warnings in root.handlers
        await b.stop()
        return attached, b._lib_warnings in root.handlers
    assert asyncio.run(go()) == (True, False)


# ---------------------------------------------------------------- what the person sees


def mock_client(message=""):
    s = Settings(mock=True, poll_seconds=60)
    b = MockBackend(s)
    b.state = "ready"
    b.printer_message = message
    return TestClient(create_app(s, b), base_url="http://localhost")


def test_a_refusal_says_why_when_the_printer_gave_a_reason():
    c = mock_client("AD5X upload failed: printer response code=2, message=Printer is Busy")
    r = c.post("/api/job/pause", headers=H)                                                         # nothing is printing, so the mock refuses
    assert r.status_code == 409
    assert r.json()["detail"] == "Printer rejected the command (AD5X upload failed: printer response code=2, message=Printer is Busy)"


def test_a_refusal_without_a_reason_is_the_plain_message():
    r = mock_client("").post("/api/job/pause", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "Printer rejected the command"


def test_a_refused_upload_through_the_real_backend_carries_the_printers_reason(backend):
    class Jobs:
        async def upload_file_ad5x(self, params):
            LIB.warning("AD5X upload failed: printer response code=%s, message=%s", 3, "The material does not match")
            return False

    backend._client = SimpleNamespace(job_control=Jobs())
    backend._status = {"state": "ready", "connected": True, "caps": {"ad5x": True, "creator5": False},
                       "station": {"slots": [{"id": 2, "name": "PLA", "color": "#161616", "has_filament": True}]}}
    s = Settings(check_code="12345678", printer_host="192.168.1.50")
    c = TestClient(create_app(s, backend), base_url="http://localhost")                             # no `with`: the real start-up is not run
    up = c.put("/api/uploads", params={"name": "a.gcode"}, content=b"G1 X1 Y1\n" * 20, headers=H).json()
    r = c.post(f"/api/uploads/{up['id']}/send", json={"start": True, "confirm": True, "mapping": {"0": 2}}, headers=H)
    assert r.status_code == 409
    assert r.json()["detail"] == "Printer rejected the command (AD5X upload failed: printer response code=3, message=The material does not match)"
