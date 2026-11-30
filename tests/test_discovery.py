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
