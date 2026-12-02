"""One picture from the printer's camera, taken when a print ends, so the history shows how it turned out.

The camera serves a never-ending MJPEG stream. We read just enough of it to cut out one complete JPEG frame, then stop.
Only the camera address the printer itself reported is ever contacted (never an address typed into a request), the read is
limited in time and size, and the result must really look like a JPEG before it is kept.
"""
from __future__ import annotations

import asyncio
import logging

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
