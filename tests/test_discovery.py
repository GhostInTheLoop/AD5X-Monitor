import asyncio

import pytest

from ffdash import discovery
from ffdash.backend import RealBackend
from ffdash.config import ConfigError, Settings
from ffdash.discovery import Found, choose, parse_network, sweep


def printer_packet(name="AD5X", serial="SNTEST0001", product_id=0x0026, product_type=0x5A02) -> bytes:
    buf = bytearray(276)
    buf[0:len(name)] = name.encode()
    buf[0x84:0x86] = (8899).to_bytes(2, "big")
    buf[0x88:0x8A] = product_id.to_bytes(2, "big")
    buf[0x8C:0x8E] = product_type.to_bytes(2, "big")
    buf[0x92:0x92 + len(serial)] = serial.encode()
    return bytes(buf)


class FakePrinter(asyncio.DatagramProtocol):
    def __init__(self, reply):
        self.reply, self.received = reply, []

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.received.append(data)
        self.transport.sendto(self.reply, addr)


async def start_fake(reply):
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(lambda: FakePrinter(reply), local_addr=("127.0.0.1", 0))
    return transport, proto, transport.get_extra_info("sockname")[1]


def test_sweep_finds_printer_and_reads_serial():
    async def go():
        transport, proto, port = await start_fake(printer_packet("AD5X", "SNTEST0001"))
        try:
            return await sweep(["127.0.0.1", "127.0.0.2"], port=port, timeout=1.0), proto
        finally:
            transport.close()

    found, proto = asyncio.run(go())
    assert found == [Found(name="AD5X", ip="127.0.0.1", serial="SNTEST0001", model="AD5X")]
    assert proto.received == [b""]  # the probe is an empty datagram


def test_sweep_ignores_unsupported_and_garbage_replies():
    async def go(reply):
        transport, _, port = await start_fake(reply)
        try:
            return await sweep(["127.0.0.1"], port=port, timeout=0.6)
        finally:
            transport.close()

    assert asyncio.run(go(printer_packet("Some Gadget", product_id=0x0001, product_type=0))) == []  # model outside scope
    assert asyncio.run(go(b"not a printer")) == []


def test_parse_network_rules():
    assert parse_network("") is None
    assert str(parse_network("192.168.1.7/24")) == "192.168.1.0/24"
    for bad in ("8.8.8.0/24", "192.168.0.0/16", "nonsense", "fe80::/64"):
        with pytest.raises(ValueError):
            parse_network(bad)


def test_choose_rules():
    a = Found("one", "192.168.1.10", "SNA", "AD5X")
    b = Found("two", "192.168.1.11", "SNB", "AD5X")
    assert choose([a])[0] == a
    assert choose([a, b], want_serial="SNB")[0] == b          # serial picks among several
    assert choose([a, b], want_host="192.168.1.10")[0] == a
    pick, why = choose([a, b])
    assert pick is None and "2 printers found" in why and "192.168.1.11" in why
    pick, why = choose([a], want_serial="SNOTHER")            # never accept a printer with a different serial
    assert pick is None and "serial" in why
    assert choose([])[0] is None


def test_settings_host_and_serial_optional_but_check_code_not():
    Settings(check_code="12345678").validate()
    Settings(check_code="12345678", scan_network="192.168.1.0/24").validate()
    with pytest.raises(ConfigError):
        Settings(scan_network="192.168.1.0/24").validate()          # no check code
    with pytest.raises(ConfigError):
        Settings(check_code="12345678", scan_network="1.2.3.0/24").validate()  # public range


def test_backend_resolves_address_and_follows_it(monkeypatch):
    s = Settings(check_code="12345678", scan_network="192.168.1.0/24")
    seen = {}

    async def fake_find(settings, host_hint=""):
        seen["hint"] = host_hint
        return [Found("AD5X", "192.168.1.77", "SNFOUND", "AD5X")]

    monkeypatch.setattr(discovery, "find_printers", fake_find)
    b = RealBackend(s)
    asyncio.run(b._resolve())
    assert (b.host, b.serial) == ("192.168.1.77", "SNFOUND") and seen["hint"] == ""
    assert b._auto_host
    assert "SNFOUND" not in b._scrub("error talking to SNFOUND")  # discovered serial is scrubbed from messages


def test_backend_refuses_a_printer_with_the_wrong_serial(monkeypatch):
    s = Settings(check_code="12345678", serial="SNMINE", scan_network="192.168.1.0/24")

    async def fake_find(settings, host_hint=""):
        return [Found("evil", "192.168.1.66", "SNOTHER", "AD5X")]

    monkeypatch.setattr(discovery, "find_printers", fake_find)
    b = RealBackend(s)
    with pytest.raises(RuntimeError):
        asyncio.run(b._resolve())
    assert b.host == ""  # the check code is never sent anywhere


def test_backend_reads_serial_for_a_known_host(monkeypatch):
    s = Settings(check_code="12345678", printer_host="192.168.1.50")
    seen = {}

    async def fake_find(settings, host_hint=""):
        seen["hint"] = host_hint
        return [Found("AD5X", "192.168.1.50", "SNREAD", "AD5X")]

    monkeypatch.setattr(discovery, "find_printers", fake_find)
    b = RealBackend(s)
    asyncio.run(b._resolve())
    assert seen["hint"] == "192.168.1.50" and b.serial == "SNREAD" and not b._auto_host


# ---------------------------------------------------------------- serial over the TCP control port

M115 = (b"CMD M115 Received.\r\nMachine Type: Flashforge AD5X\r\nMachine Name: Shop printer\r\n"
        b"Firmware: v3.1.8\r\nSN: SNTCP00042\r\nX: 220 Y: 220 Z: 220\r\nTool count: 1\r\nMac Address:aa:bb:cc:dd:ee:ff\r\nok\r\n")


async def tcp_server(commands, respond=True):
    async def handle(reader, writer):
        while data := await reader.readline():
            cmd = data.decode().strip()
            commands.append(cmd)
            if not respond:
                continue
            writer.write(M115 if cmd == "~M115" else b"CMD %s Received.\r\nControl Success.\r\nok\r\n" % cmd.encode())
            await writer.drain()
        writer.close()
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def test_tcp_identity_reads_serial_and_logs_out():
    from ffdash.discovery import tcp_identity

    async def go():
        cmds = []
        server, port = await tcp_server(cmds)
        try:
            return await tcp_identity("127.0.0.1", port=port), cmds
        finally:
            server.close()

    found, cmds = asyncio.run(go())
    assert found == Found(name="Shop printer", ip="127.0.0.1", serial="SNTCP00042", model="AD5X")
    assert cmds == ["~M601 S1", "~M115", "~M602"]  # logs in, reads, and releases the control session


def test_tcp_identity_gives_up_quietly():
    from ffdash.discovery import tcp_identity

    async def go():
        assert await tcp_identity("127.0.0.1", port=1, timeout=1.0) is None  # nothing listening
        cmds = []
        server, port = await tcp_server(cmds, respond=False)
        try:
            return await tcp_identity("127.0.0.1", port=port, timeout=1.0)
        finally:
            server.close()

    assert asyncio.run(go()) is None


def test_known_host_uses_tcp_before_udp(monkeypatch):
    async def fake_tcp(host, **kw):
        return Found("AD5X", host, "SNVIATCP", "AD5X")

    async def boom(*a, **kw):
        raise AssertionError("UDP must not be needed when TCP answers")

    monkeypatch.setattr(discovery, "tcp_identity", fake_tcp)
    monkeypatch.setattr(discovery, "sweep", boom)
    out = asyncio.run(discovery.find_printers(Settings(check_code="12345678", printer_host="192.168.3.31"), "192.168.3.31"))
    assert out == [Found("AD5X", "192.168.3.31", "SNVIATCP", "AD5X")]


def test_unreadable_serial_gives_actionable_message(monkeypatch):
    async def none(*a, **kw):
        return []

    monkeypatch.setattr(discovery, "find_printers", none)
    b = RealBackend(Settings(check_code="12345678", printer_host="192.168.3.31"))
    with pytest.raises(RuntimeError, match="Enter the serial number"):
        asyncio.run(b._resolve())


def test_network_typo_is_forgiven_or_explained():
    assert str(parse_network("192.168.3.0/24.")) == "192.168.3.0/24"   # trailing full stop from a sentence
    with pytest.raises(ValueError, match="Use a form like"):
        parse_network("192.168.3")


# ---------------------------------------------------------------- connection log lines


def _backend():
    return RealBackend(Settings(check_code="12345678", printer_host="192.168.1.50", serial="SNX"))


def test_connection_transitions_are_logged_once(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="ffdash.backend")
    b = _backend()
    st = {"model": "AD5X", "name": "Shop", "firmware": "3.1.8"}
    b._on_failure("refused"); b._on_failure("refused"); b._on_failure("refused")
    b._on_success(st); b._on_success(st); b._on_success(st)
    b._on_failure("timeout"); b._on_failure("timeout")
    b._on_success(st)
    lines = [r.getMessage() for r in caplog.records]
    assert lines == [
        "Cannot connect to the printer: refused",
        "Connected to the printer: AD5X 'Shop' (firmware 3.1.8)",
        "Lost connection to the printer: timeout",
        "Reconnected to the printer: AD5X 'Shop' (firmware 3.1.8)",
    ]


def test_long_outage_reminds_occasionally_not_constantly(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="ffdash.backend")
    b = _backend()
    for _ in range(25):
        b._on_failure("no route")
    lines = [r.getMessage() for r in caplog.records]
    assert lines[0] == "Cannot connect to the printer: no route"
    assert len(lines) == 3 and "Still unable to connect to the printer (10 attempts)" in lines[1]


def test_poll_loop_logs_and_never_leaks_secrets(monkeypatch, caplog):
    """Drive the real poll loop with a fake client: connect, drop, recover."""
    import logging
    import flashforge
    from flashforge.models import FFMachineInfo

    caplog.set_level(logging.INFO, logger="ffdash.backend")
    calls = {"n": 0}

    class FakeInfo:
        async def get(self):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("socket closed by SNX with code 12345678")  # a message that contains secrets
            return FFMachineInfo(name="Shop", firmware_version="3.1.8", is_ad5x=True)

    class FakeClient:
        def __init__(self, host, serial, code):
            self.info = FakeInfo()

        async def initialize(self):
            return True

        def cache_details(self, info):
            return True

        async def detect_camera_stream(self):
            return ""

    monkeypatch.setattr(flashforge, "FlashForgeClient", FakeClient)
    s = Settings(check_code="12345678", printer_host="192.168.1.50", serial="SNX", poll_seconds=0.05)

    async def go():
        b = RealBackend(s)
        await b.start()
        for _ in range(100):
            await asyncio.sleep(0.1)
            if any("Reconnected" in r.getMessage() for r in caplog.records):
                break
        await b.stop()

    asyncio.run(asyncio.wait_for(go(), 30))
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "Connected to the printer: AD5X 'Shop' (firmware 3.1.8)" in text
    assert "Lost connection to the printer" in text and "Reconnected to the printer" in text
    assert "SNX" not in text and "12345678" not in text  # scrubbed from the failure message
