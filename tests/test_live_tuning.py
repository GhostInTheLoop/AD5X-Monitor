"""The printer's live-tuning command carries z offset, speed and both fans together.

The library fills anything it is not given with defaults (z offset 0, fans 100%), so changing one value alone
resets the others mid-print. These tests pin down that we always send the current values of the rest.
"""
import asyncio
import inspect

from fastapi.testclient import TestClient

from ffdash.backend import MockBackend, RealBackend
from ffdash.config import Settings
from ffdash.server import create_app

H = {"X-FF-Request": "1"}


def real_backend(status):
    rb = RealBackend(Settings(check_code="12345678", printer_host="10.0.0.1", serial="SNX"))
    rb._status = status
    return rb


def test_speed_change_keeps_the_other_live_values_and_chains():
    sent = []

    class Control:
        async def _send_printer_control_cmd(self, z_offset=0.0, print_speed=100, chamber_fan_speed=100, cooling_fan_speed=100):
            sent.append((z_offset, print_speed, chamber_fan_speed, cooling_fan_speed))
            return True

    class Client:
        control = Control()

    rb = real_backend({"z_offset": 0.06, "speed_adjust": 100, "fans": {"cooling": 70, "chamber": 20}})
    rb._client = Client()
    asyncio.run(rb.set_speed(120))
    asyncio.run(rb._printer_ctl(cooling_fan_speed=40))   # straight after, before any poll: must keep the speed just set
    assert sent == [(0.06, 120, 20, 70), (0.06, 120, 20, 40)]


def test_through_the_real_library_the_payload_keeps_z_offset_and_fans(monkeypatch):
    from flashforge import Control
    from flashforge.models import FFMachineInfo
    from flashforge.models.machine_info import MachineState

    payloads = []

    async def fake_send(self, command, args):
        payloads.append(args)
        return True

    class Info:
        async def get(self):
            return FFMachineInfo(machine_state=MachineState.PRINTING, current_print_layer=20, status="printing")

    class Client:
        info = Info()
        is_ad5x = True

    monkeypatch.setattr(Control, "send_control_command", fake_send)
    rb = real_backend({"z_offset": 0.06, "speed_adjust": 100, "fans": {"cooling": 70, "chamber": 20}})
    rb._client = Client(); rb._client.control = Control(rb._client)
    assert asyncio.run(rb.set_speed(130))
    assert payloads[0]["zAxisCompensation"] == 0.06 and payloads[0]["speed"] == 130
    assert payloads[0]["coolingFan"] == 70 and payloads[0]["chamberFan"] == 20
    # for contrast: the library's own single-value call would have sent z offset 0 and both fans at 100%
    asyncio.run(rb._client.control.set_speed_override(130))
    assert payloads[1]["zAxisCompensation"] == 0.0 and payloads[1]["coolingFan"] == 100


def test_library_private_command_signature_is_what_we_rely_on():
    from flashforge import Control

    params = set(inspect.signature(Control._send_printer_control_cmd).parameters)
    assert {"z_offset", "print_speed", "chamber_fan_speed", "cooling_fan_speed"} <= params


def test_speed_endpoint_only_works_while_printing():
    s = Settings(mock=True, poll_seconds=60)
    b = MockBackend(s)
    with TestClient(create_app(s, b), base_url="http://localhost") as c:
        assert c.post("/api/speed", json={"percent": 110}, headers=H).status_code == 200
        b.state = "ready"
        r = c.post("/api/speed", json={"percent": 110}, headers=H)
        assert r.status_code == 409 and "while printing" in r.json()["detail"]
