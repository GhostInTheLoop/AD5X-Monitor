"""Find the printer on the LAN so the IP address and serial number need not be typed in.

Printers answer an empty UDP datagram on port 48899 with a small description (name, model, serial
number). Two ways to ask:

* broadcast / multicast (the library's own discovery). Works when this process shares the LAN, but a
  Home Assistant add-on runs in a bridged container where broadcasts never leave, so
* a unicast sweep of a configured private network (``scan_network``), which does work from a bridge.

Discovery is only ever a convenience for finding the address. If a serial number is configured, only a
printer reporting exactly that serial is accepted, so a look-alike device cannot make the app send the
check code to the wrong place.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from dataclasses import dataclass
from typing import Iterable

from .config import Settings

log = logging.getLogger("ffdash.discovery")

PORT = 48899
MAX_SWEEP_HOSTS = 1024  # a /22


@dataclass(frozen=True)
class Found:
    name: str
    ip: str
    serial: str
    model: str


def _supported_models() -> set[str]:
    from flashforge import PrinterModel

    return {
        PrinterModel.AD5X, PrinterModel.ADVENTURER_5M, PrinterModel.ADVENTURER_5M_PRO,
        PrinterModel.CREATOR_5, PrinterModel.CREATOR_5_PRO,
    }


def parse_network(text: str) -> ipaddress.IPv4Network | None:
    """Validate a scan range. Empty means none; anything public or oversized is rejected."""
    text = (text or "").strip().rstrip(".,;")  # forgive trailing punctuation from copy/paste
    if not text:
        return None
    try:
        net = ipaddress.ip_network(text, strict=False)
    except ValueError as err:
        raise ValueError(f"Not a valid network: {text!r}. Use a form like 192.168.1.0/24") from err
    if not isinstance(net, ipaddress.IPv4Network):
        raise ValueError("Only IPv4 networks can be scanned")
    if not net.is_private:
        raise ValueError("Refusing to scan a public network; use a private range such as 192.168.1.0/24")
    if net.num_addresses > MAX_SWEEP_HOSTS + 2:
        raise ValueError(f"Network too large to scan (max {MAX_SWEEP_HOSTS} hosts, i.e. /22)")
    return net


def _parse(data: bytes, ip: str, wanted: set[str]) -> Found | None:
    from flashforge import PrinterDiscovery

    p = PrinterDiscovery().parse_discovery_response(data, ip)
    if p is None or str(p.model) not in {str(m) for m in wanted}:
        return None
    return Found(name=p.name or "", ip=p.ip_address, serial=p.serial_number or "", model=str(p.model))


class _Collector(asyncio.DatagramProtocol):
    def __init__(self, queue: asyncio.Queue) -> None:
        self.queue = queue

    def datagram_received(self, data: bytes, addr) -> None:
        self.queue.put_nowait((data, addr[0]))

    def error_received(self, exc: Exception) -> None:  # unreachable hosts are expected in a sweep
        pass


async def sweep(targets: Iterable[str], port: int = PORT, timeout: float = 3.0) -> list[Found]:
    """Unicast the discovery datagram to each target and collect printer answers."""
    wanted = _supported_models()
    queue: asyncio.Queue = asyncio.Queue()
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(lambda: _Collector(queue), local_addr=("0.0.0.0", 0))
    found: dict[str, Found] = {}
    replies = 0
    try:
        for i, ip in enumerate(targets):
            try:
                transport.sendto(b"", (ip, port))
            except OSError:
                continue
            if i % 64 == 63:  # do not burst hundreds of datagrams at once
                await asyncio.sleep(0.02)
        deadline = loop.time() + timeout
        while (left := deadline - loop.time()) > 0:
            try:
                data, ip = await asyncio.wait_for(queue.get(), timeout=left)
            except asyncio.TimeoutError:
                break
            replies += 1
            hit = _parse(data, ip, wanted)
            if hit:
                found[hit.ip] = hit
    finally:
        transport.close()
    if replies and not found:
        log.info("Received %d UDP reply(ies) but none from a supported printer", replies)
    elif not replies:
        log.info("No UDP reply from any scanned address")
    return list(found.values())


TCP_PORT = 8899
_SN = re.compile(r"^\s*SN:\s*(\S+)", re.M | re.I)
_TYPE = re.compile(r"^\s*Machine Type:\s*(.+?)\s*$", re.M | re.I)
_NAME = re.compile(r"^\s*Machine Name:\s*(.+?)\s*$", re.M | re.I)


async def tcp_identity(host: str, port: int = TCP_PORT, timeout: float = 4.0) -> Found | None:
    """Ask a printer at a known address for its serial number over its TCP control port.

    This is a direct connection, so it works from a bridged container where UDP discovery cannot.
    We log in, read the machine information, and log out again at once so the printer's single
    control session is not left occupied.
    """
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return None

    async def ask(cmd: str) -> str:
        writer.write(cmd.encode() + b"\r\n")
        await writer.drain()
        buf = b""
        while True:
            try:
                chunk = await asyncio.wait_for(reader.read(4096), 1.0)
            except asyncio.TimeoutError:
                break
            if not chunk:
                break
            buf += chunk
            if buf.rstrip().lower().endswith(b"ok"):
                break
        return buf.decode("utf-8", errors="ignore")

    try:
        await ask("~M601 S1")
        info = await ask("~M115")
        try:
            await ask("~M602")
        except OSError:
            pass
    except OSError:
        return None
    finally:
        writer.close()
    sn = _SN.search(info)
    if not sn:
        log.info("The printer's control port answered but did not report a serial number")
        return None
    kind, name = _TYPE.search(info), _NAME.search(info)
    kind_text = kind.group(1) if kind else ""
    model = "AD5X" if "AD5X" in kind_text.upper() else (kind_text or "FlashForge")
    return Found(name=name.group(1) if name else "", ip=host, serial=sn.group(1), model=model)


async def broadcast(timeout_ms: int = 4000) -> list[Found]:
    """The library's broadcast + multicast discovery (only useful when the LAN is directly reachable)."""
    from flashforge import DiscoveryOptions, PrinterDiscovery

    wanted = {str(m) for m in _supported_models()}
    try:
        printers = await PrinterDiscovery().discover(
            DiscoveryOptions(timeout=timeout_ms, idle_timeout=1500, max_retries=1)
        )
    except Exception as err:  # no usable socket, no route, ...
        log.info("Broadcast discovery unavailable: %s", err.__class__.__name__)
        return []
    return [
        Found(p.name or "", p.ip_address, p.serial_number or "", str(p.model))
        for p in printers
        if str(p.model) in wanted
    ]


async def find_printers(settings: Settings, host_hint: str = "") -> list[Found]:
    """Collect candidates from every method that applies, de-duplicated by IP."""
    results: dict[str, Found] = {}
    if host_hint:  # we know where it is and only need the serial number
        direct = await tcp_identity(host_hint)
        if direct:
            return [direct]
        for f in await sweep([host_hint]):
            results[f.ip] = f
        return list(results.values())
    for f in await broadcast():
        results[f.ip] = f
    net = parse_network(settings.scan_network)
    if net is not None:
        for f in await sweep([str(h) for h in net.hosts()]):
            results[f.ip] = f
    return list(results.values())


def choose(found: list[Found], want_serial: str = "", want_host: str = "") -> tuple[Found | None, str]:
    """Pick the printer to use, or explain why none can be chosen."""
    cands = list(found)
    if want_host:
        cands = [f for f in cands if f.ip == want_host]
    if want_serial:
        cands = [f for f in cands if f.serial == want_serial]
    if len(cands) == 1:
        return cands[0], ""
    if not cands:
        if want_serial:
            return None, "No printer with the configured serial number answered"
        return None, (
            "No printer found. Enable LAN Mode on the printer, and either set the printer IP address "
            "or the network to scan (for example 192.168.1.0/24)"
        )
    names = ", ".join(f"{f.model} '{f.name}' at {f.ip}" for f in cands)
    return None, f"{len(cands)} printers found ({names}); set the printer IP address or serial number to pick one"
