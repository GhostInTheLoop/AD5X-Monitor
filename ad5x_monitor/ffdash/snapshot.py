"""One picture from the printer's camera, taken when a print ends, so the history shows how it turned out.

The camera serves a never-ending MJPEG stream. We read just enough of it to cut out one complete JPEG frame, then stop.
Only the camera address the printer itself reported is ever contacted (never an address typed into a request), the read is
limited in time and size, and the result must really look like a JPEG before it is kept.
"""
from __future__ import annotations

import asyncio
import logging

import aiohttp

log = logging.getLogger("ffdash.snapshot")

MAX_FRAME = 1_500_000          # a frame larger than this is not kept
MAX_READ = 3_000_000           # never read more than this from the stream
TOTAL_SECONDS = 8.0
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
