"""One picture from the printer's camera, taken when a print ends, so the history shows how it turned out.

The camera serves a never-ending MJPEG stream. We read just enough of it to cut out one complete JPEG frame, then stop.
Only the camera address the printer itself reported is ever contacted (never an address typed into a request), the read is
limited in time and size, and the result must really look like a JPEG before it is kept.
"""
from __future__ import annotations

import asyncio
import logging

from typing import Any
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger("ffdash.snapshot")

MAX_FRAME = 1_500_000          # a frame larger than this is not kept
MAX_READ = 3_000_000           # never read more than this from the stream
TOTAL_SECONDS = 8.0
PROBE_CONNECT_S, PROBE_READ_S = 4.0, 5.0     # how long the camera check waits to connect and for an answer
_SOI, _EOI = b"\xff\xd8\xff", b"\xff\xd9"


def first_frame(buffer: bytes) -> bytes | None:
    """The first complete JPEG in `buffer`, or None if there is not one yet."""
    start = buffer.find(_SOI)
    while start >= 0:
        end = buffer.find(_EOI, start + len(_SOI))
        if end < 0:
            return None                                             # the frame has not fully arrived yet
        if end + 2 - start > 200:                                   # a real frame, not a stray marker pair
            return buffer[start:end + 2]
        start = buffer.find(_SOI, start + 1)                        # that start marker led nowhere: try the next one
    return None


def _where(url: str) -> str:
    """host:port of a camera address, for the message (never the path or anything after it)."""
    try:
        netloc = urlparse(url).netloc
    except ValueError:
        return "that address"
    return "".join(c for c in netloc if c.isprintable())[:60] or "that address"


def camera_error_text(err: BaseException, url: str = "") -> str:
    """A plain-words reason for a failed camera connection."""
    if isinstance(err, asyncio.TimeoutError):
        return "The camera did not answer in time"
    if isinstance(err, aiohttp.ServerDisconnectedError):
        return ("The camera accepted the connection but hung up without sending any video. Its stream may be switched off, busy with "
                "another viewer, or only available while it is recording")
    if isinstance(err, (aiohttp.ClientConnectorError, ConnectionError)):
        return f"Could not connect to the camera at {_where(url)} (is it switched on, and is its port reachable?)"
    return f"The camera connection failed ({err.__class__.__name__})"


def camera_problem(status: int, content_type: str) -> str:
    """Why a camera's answer cannot be used for the live view ("" when it can)."""
    if status != 200:
        return f"The camera answered with HTTP {status}"
    if not content_type.lower().startswith("multipart/x-mixed-replace"):
        shown = "".join(c for c in content_type if c.isprintable())[:40] or "nothing"
        return f"The camera answered, but not with a video stream (it sent '{shown}')"
    return ""


async def probe_camera(url: str) -> tuple[bool, str]:
    """Can the live view open this camera? Returns (ok, a plain-words reason when it cannot). Never raises."""
    if not url:
        return False, "The printer did not report a camera address"
    try:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=PROBE_CONNECT_S, sock_read=PROBE_READ_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                reason = camera_problem(resp.status, resp.headers.get("Content-Type", ""))
                return (not reason), reason
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError) as err:
        return False, camera_error_text(err, url)


def split_frame(buffer: bytes) -> tuple[bytes | None, bytes]:
    """The first complete JPEG in `buffer` and what follows it; (None, what is worth keeping) if there is no complete one yet."""
    start = buffer.find(_SOI)
    while start >= 0:
        end = buffer.find(_EOI, start + len(_SOI))
        if end < 0:
            return None, buffer[start:]                              # the frame has not fully arrived yet
        if end + 2 - start > 200:
            return buffer[start:end + 2], buffer[end + 2:]
        start = buffer.find(_SOI, start + 1)
    return None, buffer[-3:]                                          # keep a possible start marker that was cut in two


async def _port_open(host: str, port: int, timeout: float) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


async def _try_get(url: str, version: Any, timeout: float, want: str) -> tuple[bool, str]:
    """One test request. `want` is "stream" (video should start), "jpeg" (one picture) or "any". Never raises."""
    try:
        client_timeout = aiohttp.ClientTimeout(total=None, sock_connect=timeout, sock_read=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout, version=version) as session:
            async with session.get(url) as resp:
                ctype = "".join(c for c in resp.headers.get("Content-Type", "") if c.isprintable())[:50] or "no content type"
                head = f"HTTP {resp.status}, {ctype}"
                if resp.status != 200:
                    return False, head
                if want == "any":
                    return True, head
                buf = b""
                async for chunk in resp.content.iter_chunked(8192):
                    buf += chunk
                    if first_frame(buf) is not None:
                        return True, f"{head}, a picture of {len(first_frame(buf)) // 1024 + 1} KB arrived"
                    if len(buf) > MAX_READ:
                        break
                return False, f"{head}, but no picture arrived"
    except aiohttp.ServerDisconnectedError:
        return False, "The camera hung up without answering"                  # neutral: this test may not be asking for video
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError, ValueError) as err:
        return False, camera_error_text(err, url)


async def diagnose_camera(host: str, port: int = 8080, other_ports: tuple[int, ...] = (80, 8554), timeout: float = 4.0) -> list[dict[str, Any]]:
    """Try the usual ways a printer camera can be reached and report each result in plain words. Only `host` is contacted."""
    if not host:
        return [{"test": "Camera address", "ok": False, "result": "The printer's address is not known yet"}]
    out: list[dict[str, Any]] = []
    ports = (port, *other_ports)
    opened = await asyncio.gather(*[_port_open(host, p, min(timeout, 2.0)) for p in ports])
    for p, is_open in zip(ports, opened):
        out.append({"test": f"Port {p}", "ok": is_open, "result": "accepts connections" if is_open else "does not answer"})
    if opened[0]:
        base = f"http://{host}:{port}"
        for label, path, version, want in (
            ("Live stream (HTTP/1.1)", "/?action=stream", aiohttp.HttpVersion11, "stream"),
            ("Live stream (HTTP/1.0)", "/?action=stream", aiohttp.HttpVersion10, "stream"),
            ("Single picture", "/?action=snapshot", aiohttp.HttpVersion11, "jpeg"),
            ("Camera start page", "/", aiohttp.HttpVersion11, "any"),
        ):
            ok, result = await _try_get(base + path, version, timeout, want)
            out.append({"test": label, "ok": ok, "result": result})
    return out


async def capture_jpeg(url: str) -> bytes | None:
    """Fetch one JPEG frame from an MJPEG (or single-JPEG) camera address. Returns None on any problem; never raises."""
    if not url:
        return None

    async def read() -> bytes | None:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=4, sock_read=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return None
                buf = b""
                async for chunk in resp.content.iter_chunked(8192):
                    buf += chunk
                    frame = first_frame(buf)
                    if frame is not None:
                        return frame if len(frame) <= MAX_FRAME else None
                    if len(buf) > MAX_READ:
                        return None
        return None

    try:
        return await asyncio.wait_for(read(), TOTAL_SECONDS)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as err:
        log.info("Could not take a camera picture: %s", err.__class__.__name__)
        return None
